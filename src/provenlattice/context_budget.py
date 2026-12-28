"""Candidate-level context budget control and source slicing (PL-03, A1 amended).

Implements the Owner-approved Contract Amendment A1 (D1-D6) for #230.

Public status enum (D1 / ruling D):
    available | empty | budget_forced_minimal | budget_insufficient

- ``available``: content delivered; partial budget trimming and/or omitted
  candidate pagination is expressed by ``truncation.truncated=true`` (there is
  no separate "trimmed" success status);
- ``empty``: no candidates;
- ``budget_forced_minimal``: requested budget >= minimum legal response but
  only the minimal legal delivery fits (everything beyond the primary
  navigation, including primary source slices, was cut by the budget); the
  response still satisfies ``serialized_bytes <= context_budget``;
- ``budget_insufficient``: requested budget < ``minimum_legal_bytes``; the
  response is still legal JSON, reports ``budget.budget_satisfied=false`` and
  ``budget.exception`` (requested bytes, minimum legal bytes, actual
  serialized bytes, reason).  The actual byte count may exceed the request and
  MUST be reported truthfully (never disguised as budget-satisfied).

Byte accounting (D3 / D6):
    canonical compact JSON, UTF-8: ``json.dumps(payload, ensure_ascii=False,
    separators=(",", ":"), sort_keys=True).encode("utf-8")`` over the FINAL
    complete response object, including ``budget`` metadata, ``truncation``,
    ``continuation``, omission summaries, ``token_estimate`` and the
    ``serialized_bytes`` fields themselves, resolved by a bounded fixed-point
    iteration in ``_finalize``.  Top-level ``serialized_bytes``,
    ``budget.serialized_bytes`` and (when present) the exception's
    ``serialized_bytes`` are always the same number and equal the actual
    canonical byte count of the emitted object.  The CLI delivers exactly
    these canonical bytes followed by one terminal newline; the terminal
    newline is explicitly NOT counted in ``serialized_bytes``.

Omission accounting (D2):
    ``omitted_count``           candidates not delivered for any reason
    ``omitted_by_budget_count`` candidates not delivered because of budget
    ``omitted_slice_count``     source slices of retained candidates dropped
                                because of budget (primary exception, D5)
    ``dedup_slice_count``       duplicate slice references collapsed; a
                                separate statistic, never converted into a
                                candidate omission count.
    Primary identity never enters the candidate omission lists/counts (D5).

Continuation (D4, ruling B):
    ``continuation = {"entries": [...], "cursor": {...}|null,
    "next_record_minimum_bytes": int|null}``.
    - ``entries`` carry the primary source recovery command: ``task-context``
      with ``{"symbol": name}`` for symbol candidates (the same deterministic
      resolution the retrieval probe used) and ``retrieval`` with
      ``{"task_text": file, "mode": "path"}`` for file candidates (no symbol
      id is ever forged) - each matches the real CLI argument contract;
    - ``cursor`` = ``{"offset": int, "input_digest": sha256}`` paginates the
      deterministic omitted-candidate list in INPUT candidate order.  Callers
      pass ``omitted_cursor`` back; a digest or offset mismatch is rejected
      with ``ValueError`` (fail-closed).  A page never repeats or silently
      skips entries; when zero further records fit the budget the cursor is
      withheld (no zero-progress loop) and ``next_record_minimum_bytes``
      states the minimum budget needed for the next record.

Slices (ruling C/E):
    Slice id = ``slice:<file>:<start>:<end>:<content-sha8>``: a slice is shared
    only when position AND content are identical; same position with different
    content yields distinct ids (never silently overwritten).  Slices carry
    ``start_byte``/``end_byte`` where the file is readable.
    ``slices_status`` per retained unit: ``included`` / ``omitted_by_budget``
    / ``unavailable`` (missing file, unreadable, invalid range, or outside the
    repository scope - never mislabelled as a budget omission).
    Source reads stay inside ``repo_root`` and, when the caller supplies
    ``allowed_files`` (the graph ``files`` inventory), only that inventory.

Missing ``definition_flag`` is reported as ``null`` (unknown), never inferred
as a definite declaration state (ruling E).

The budget applies to a single delivery only; ``task-context`` V0 keeps its
own 6000-byte path (not touched, no dual-track trimming).  No persistence, no
wall-clock fields, no external services, no model calls.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

# Frozen bounds (R6 graph span 60 lines / R8 text window 13 lines).
GRAPH_SLICE_MAX_LINES = 60
TEXT_WINDOW_MAX_LINES = 13
# Follows task-context V0's 6000-byte cap semantics.
DEFAULT_CONTEXT_BUDGET = 6000

SCHEMA = "pl-03-context-budget-v1"

STATUS_AVAILABLE = "available"
STATUS_EMPTY = "empty"
STATUS_BUDGET_FORCED_MINIMAL = "budget_forced_minimal"
STATUS_BUDGET_INSUFFICIENT = "budget_insufficient"

REASON_BELOW_MINIMUM = "requested_below_minimum_legal_response"
TOKEN_ESTIMATE_NOTE = "estimate only; actual model tokens depend on the consuming model"
_FINALIZE_LIMIT = 32


def canonical_serialize(value) -> str:
    """Deterministic canonical JSON (key order sorted, compact, UTF-8)."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def canonical_bytes(value) -> int:
    return len(canonical_serialize(value).encode("utf-8"))


def _normalize_path(path) -> str:
    return (path or "").replace("\\", "/")


# -- slices ---------------------------------------------------------------------

def _inside_root(root: Path, relative: str) -> bool:
    """Path confinement: the source read must stay inside the repository."""
    try:
        resolved_root = root.resolve()
        target = (root / relative).resolve()
    except (OSError, ValueError):
        return False
    return target == resolved_root or resolved_root in target.parents


def _byte_offsets(all_lines: list[str], start: int, end: int) -> tuple[int, int]:
    before = "\n".join(all_lines[:start - 1])
    text = "\n".join(all_lines[start - 1:end])
    start_byte = len((before + ("\n" if before else "")).encode("utf-8"))
    end_byte = start_byte + len(text.encode("utf-8"))
    return start_byte, end_byte


def _read_lines(root: Path, relative: str, allowed: set[str] | None
                ) -> list[str] | None:
    """Read repository source within the scope; ``None`` when unavailable."""
    if not relative or not _inside_root(root, relative):
        return None
    if allowed is not None and relative not in allowed:
        return None
    try:
        return (root / relative).read_text(encoding="utf-8", errors="replace").splitlines()
    except (OSError, UnicodeError):
        return None


def _slice_id(file: str, start: int, end: int, lines: list[dict]) -> str:
    digest = hashlib.sha256("\n".join(item["text"] for item in lines)
                             .encode("utf-8")).hexdigest()[:8]
    return f"slice:{file}:{start}:{end}:{digest}"


def _build_slices(candidate: dict, root: Path | None,
                  allowed: set[str] | None) -> list[dict]:
    """Derive bound source slices for one candidate (position + content ids).

    Priority: explicit ``text_windows`` (13-line windows produced by PL-01),
    then the symbol span (60-line bound).  Unavailable source yields ``[]``
    (the unit is then marked ``slices_status="unavailable"``).
    """
    file = _normalize_path(candidate.get("file"))
    if not file or root is None:
        return []
    disk_lines = _read_lines(root, file, allowed)
    slices: list[dict] = []
    windows = candidate.get("text_windows") or []
    for window in windows:
        lines = window.get("lines")
        start = window.get("start_line")
        end = window.get("end_line")
        if not lines or start is None or end is None:
            continue
        start, end = int(start), int(end)
        items = [{"n": int(item["n"]), "text": str(item["text"])} for item in lines]
        if end - start + 1 > TEXT_WINDOW_MAX_LINES:
            end = start + TEXT_WINDOW_MAX_LINES - 1
            items = items[:TEXT_WINDOW_MAX_LINES]
        if start < 1 or end < start:
            continue
        start_byte = end_byte = None
        if disk_lines is not None and end <= len(disk_lines):
            start_byte, end_byte = _byte_offsets(disk_lines, start, end)
        slices.append({"slice_id": _slice_id(file, start, end, items),
                       "file": file, "start_line": start, "end_line": end,
                       "start_byte": start_byte, "end_byte": end_byte,
                       "source": "text", "lines": items})
    if slices:
        return slices
    if disk_lines is None:
        return []
    start = candidate.get("start_line")
    end = candidate.get("end_line")
    if start is None or end is None:
        return []
    try:
        start, end = int(start), int(end)
    except (TypeError, ValueError):
        return []
    start = max(start, 1)
    end = min(max(end, start), len(disk_lines))
    end = min(end, start + GRAPH_SLICE_MAX_LINES - 1)
    if end < start:
        return []
    items = [{"n": number, "text": disk_lines[number - 1]}
             for number in range(start, end + 1)]
    start_byte, end_byte = _byte_offsets(disk_lines, start, end)
    slices.append({"slice_id": _slice_id(file, start, end, items),
                   "file": file, "start_line": start, "end_line": end,
                   "start_byte": start_byte, "end_byte": end_byte,
                   "source": "graph", "lines": items})
    return slices


# -- navigation / identity --------------------------------------------------------

def _nav_of(candidate: dict, definition_flags: dict | None) -> dict:
    """Lightweight navigation metadata (identity + position + source).

    ``definition_flag`` is ``None`` when the caller did not supply a definite
    flag for the symbol (missing information is never inferred).
    """
    symbol_id = candidate.get("symbol_id")
    definition_flag = None
    if symbol_id is not None and definition_flags is not None \
            and symbol_id in definition_flags:
        definition_flag = bool(definition_flags[symbol_id])
    return {
        "name": str(candidate.get("name") or ""),
        "kind": str(candidate.get("kind") or "Symbol"),
        "file": _normalize_path(candidate.get("file")),
        "start_line": candidate.get("start_line"),
        "end_line": candidate.get("end_line"),
        "symbol_id": symbol_id,
        "source": str(candidate.get("source") or "graph"),
        "rank": int(candidate.get("rank") or 0),
        "entry_source": sorted(str(item) for item in (candidate.get("entry_source") or [])),
        "definition_flag": definition_flag,
    }


def _light_identity(nav: dict) -> dict:
    """Identity record used in omission entries and pagination."""
    return {key: nav[key] for key in
            ("name", "kind", "file", "start_line", "end_line",
             "symbol_id", "source", "rank", "definition_flag")}


def _continuation_for(nav: dict) -> dict:
    """Traceable continuation executable against the real CLI contract.

    - symbol candidates: ``provenlattice task-context <name>`` (the same
      deterministic name resolution the retrieval probe used);
    - file candidates (no symbol id - never forged): ``provenlattice retrieval
      <file> --mode path``.
    """
    if nav.get("symbol_id"):
        return {"command": "task-context", "args": {"symbol": nav["name"]}}
    if nav.get("file"):
        return {"command": "retrieval", "args": {"task_text": nav["file"],
                                                  "mode": "path"}}
    return {"command": "retrieval", "args": {"task_text": nav["name"]}}


def _input_digest(candidates: list[dict], budget_bytes: int,
                  protected: set, snapshot: str) -> str:
    """SHA-256 over the deterministic candidate identity sequence + params.

    Binds the cursor to the candidate input, the budget (which determines the
    trimming result hence pagination), the primary identities and the snapshot
    identity supplied by the caller (e.g. the base commit).
    """
    identities = []
    for candidate in candidates:
        identities.append([
            str(candidate.get("name") or ""),
            str(candidate.get("kind") or ""),
            _normalize_path(candidate.get("file")),
            candidate.get("start_line"), candidate.get("end_line"),
            candidate.get("symbol_id"),
            str(candidate.get("source") or ""),
            int(candidate.get("rank") or 0),
        ])
    payload = {"candidates": identities, "budget_bytes": budget_bytes,
               "primary_identities": sorted(str(item) for item in protected),
               "snapshot": str(snapshot or "")}
    return hashlib.sha256(canonical_serialize(payload).encode("utf-8")).hexdigest()


# -- envelope construction and fixed point ------------------------------------------

def _finalize(envelope: dict) -> dict:
    """Resolve ``serialized_bytes`` by a bounded fixed point.

    The byte count includes the ``serialized_bytes`` fields themselves, the
    ``budget`` metadata, ``token_estimate`` and everything else in the final
    object.  Iteration starts from 0; the byte length is monotone in the
    written value, so the sequence converges to the least fixed point.  The
    loop is bounded; failure to converge would be a programming error.
    """
    budget = envelope["budget"]
    exception = budget.get("exception")
    value = 0
    if exception is not None:
        exception["serialized_bytes"] = 0
    for _ in range(_FINALIZE_LIMIT):
        envelope["serialized_bytes"] = value
        budget["serialized_bytes"] = value
        if exception is not None:
            exception["serialized_bytes"] = value
        envelope["token_estimate"] = {
            "estimated": round(value / 4), "method": "bytes/4",
            "note": TOKEN_ESTIMATE_NOTE}
        measured = canonical_bytes(envelope)
        if measured == value:
            return envelope
        value = measured
    raise RuntimeError("serialized_bytes fixed point did not converge")


def _envelope(units: list[dict], unit_slice_ids: list[list[str]],
              slice_store: dict[str, dict], kept: set[int],
              kept_slices: set[str], slices_status: dict[int, str],
              page: list[dict],
              counts: dict, truncation: dict, continuation_entries: list[dict],
              cursor: dict | None, next_record_minimum: int | None,
              requested: int, minimum_legal: int, status: str,
              budget_satisfied: bool, exception: dict | None) -> dict:
    kept_slice_ids = sorted(
        slice_id for index in kept for slice_id in unit_slice_ids[index]
        if slice_id in kept_slices)
    return {
        "schema": SCHEMA,
        "status": status,
        "units": [{"nav": units[index],
                   "slices": [slice_id for slice_id in unit_slice_ids[index]
                              if slice_id in kept_slices],
                   "slices_status": slices_status[index]}
                  for index in sorted(kept)],
        "slices": {slice_id: slice_store[slice_id] for slice_id in kept_slice_ids},
        "omitted_by_budget": page,
        "omitted_unit": [],
        "omitted_count": counts["omitted_count"],
        "omitted_by_budget_count": counts["omitted_by_budget_count"],
        "omitted_slice_count": counts["omitted_slice_count"],
        "dedup_slice_count": counts["dedup_slice_count"],
        "truncation": truncation,
        "continuation": {"entries": continuation_entries, "cursor": cursor,
                         "next_record_minimum_bytes": next_record_minimum},
        "budget": {"requested_bytes": requested,
                   "minimum_legal_bytes": minimum_legal,
                   "serialized_bytes": 0,
                   "budget_satisfied": budget_satisfied,
                   "exception": exception},
        "serialized_bytes": 0,
        "token_estimate": None,
    }


# -- public entry -----------------------------------------------------------------------

def assemble_context(
    candidates: list[dict],
    budget_bytes: int = DEFAULT_CONTEXT_BUDGET,
    *,
    repo_root: str | Path = "",
    definition_flags: dict | None = None,
    primary_identities: tuple = (),
    omitted_cursor: dict | None = None,
    snapshot: str = "",
    allowed_files=None,
) -> dict:
    """Assemble a candidate delivery under one ``context_budget`` (A1 amended).

    ``candidates`` are ``RetrievalCandidate.to_dict()``-shaped dicts (already
    ranked, deterministic input order).  ``omitted_cursor`` is the stateless
    pagination cursor returned by a previous call.  Raises ``ValueError`` for
    invalid budgets and for digest / offset cursor mismatches (fail-closed).
    """
    if not isinstance(budget_bytes, int) or isinstance(budget_bytes, bool):
        raise ValueError("budget_bytes must be an int")
    if budget_bytes < 0:
        raise ValueError("budget_bytes must be >= 0")
    if candidates is None:
        raise ValueError("candidates must be a list")
    root = Path(repo_root) if repo_root else None
    protected = set(primary_identities)
    allowed = None if allowed_files is None else {
        _normalize_path(str(item)) for item in allowed_files}

    digest = _input_digest(candidates, budget_bytes, protected, snapshot)
    cursor_offset = 0
    if omitted_cursor is not None:
        if not isinstance(omitted_cursor, dict):
            raise ValueError("omitted_cursor must be an object")
        offset = omitted_cursor.get("offset")
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise ValueError("omitted_cursor.offset invalid")
        if omitted_cursor.get("input_digest") != digest:
            raise ValueError("omitted_cursor digest mismatch")
        cursor_offset = offset

    units: list[dict] = []
    unit_slice_ids: list[list[str]] = []
    primary: list[int] = []
    all_slices: list[list[dict]] = []
    for candidate in candidates:
        nav = _nav_of(candidate, definition_flags)
        units.append(nav)
        all_slices.append(_build_slices(candidate, root, allowed))
        unit_slice_ids.append([descriptor["slice_id"]
                               for descriptor in all_slices[-1]])
        is_primary = (nav["rank"] == 1 or nav["symbol_id"] in protected
                      or nav["file"] in protected or nav["name"] in protected)
        if is_primary:
            primary.append(len(units) - 1)

    # Content-addressed slice pool: sharing happens only for identical
    # position AND content (the id embeds the content digest); distinct
    # content at the same position stays distinct, never silently merged.
    slice_store: dict[str, dict] = {}
    for index in range(len(units)):
        for descriptor in all_slices[index]:
            existing = slice_store.get(descriptor["slice_id"])
            if existing is None:
                slice_store[descriptor["slice_id"]] = {
                    key: descriptor[key] for key in
                    ("file", "start_line", "end_line", "start_byte",
                     "end_byte", "source", "lines")}
            elif existing["lines"] != descriptor["lines"]:
                # Content-addressed ids make this a hashing anomaly: fail
                # loudly instead of silently overwriting different content.
                raise RuntimeError(
                    f"slice id content consistency violation: {descriptor['slice_id']}")
    distinct_ids = {slice_id for ids in unit_slice_ids for slice_id in ids}
    total_references = sum(len(ids) for ids in unit_slice_ids)
    dedup_slice_count = total_references - len(distinct_ids)

    primary_set = set(primary)
    default_status = {index: ("included" if unit_slice_ids[index]
                              else "unavailable")
                      for index in range(len(units))}
    droppable_order = sorted(
        (index for index in range(len(units)) if index not in primary_set),
        key=lambda index: (-units[index]["rank"], units[index]["name"]))

    def counts_of(omitted_full: list[dict], omitted_slice_count: int) -> dict:
        return {"omitted_count": len(omitted_full),
                "omitted_by_budget_count": sum(
                    1 for item in omitted_full
                    if item["reason"] == "budget_unit"),
                "omitted_slice_count": omitted_slice_count,
                "dedup_slice_count": dedup_slice_count}

    def truncation_of(total: int, returned: int, next_offset: int | None,
                      flagged: bool) -> dict:
        return {"truncated": flagged,
                "omitted_by_budget": {"returned": returned, "total": total},
                "next_offset": next_offset}

    def continuation_entries_of(kept: set[int], kept_slices: set[str]) -> list[dict]:
        entries: list[dict] = []
        for index in primary:
            if index in kept and unit_slice_ids[index] \
                    and not kept_slices.intersection(unit_slice_ids[index]):
                entries.append(_continuation_for(units[index]))
        return entries

    # ---- minimum legal response (A1.1) -------------------------------------------
    minimal_kept = set(primary)
    minimal_status = {index: ("omitted_by_budget" if unit_slice_ids[index]
                              else "unavailable") for index in primary}
    minimal_omitted = [{"identity": _light_identity(units[index]),
                        "reason": "budget_unit"}
                       for index in sorted(
                           (i for i in range(len(units)) if i not in primary_set))]
    minimal_omitted_slice_count = sum(len(unit_slice_ids[index]) for index in primary)
    minimal_counts = counts_of(minimal_omitted, minimal_omitted_slice_count)
    minimal_entries = continuation_entries_of(minimal_kept, set())
    if cursor_offset > len(minimal_omitted):
        raise ValueError("omitted_cursor offset out of range")

    def minimal_envelope(minimum_legal: int, status: str, budget_satisfied: bool,
                         exception: dict | None, *,
                         next_record_minimum: int | None = None,
                         page: list[dict] | None = None, returned: int = 0,
                         cursor: dict | None = None,
                         next_offset: int | None = None,
                         flagged: bool | None = None) -> dict:
        """Minimal-content envelope: primary units only, slices omitted."""
        page_entries = list(page or [])
        if flagged is None:
            flagged = bool(minimal_omitted) or minimal_omitted_slice_count > 0
        truncation = truncation_of(len(minimal_omitted), returned,
                                   next_offset, flagged)
        envelope = _envelope(
            units, unit_slice_ids, slice_store, minimal_kept, set(),
            minimal_status, page_entries, minimal_counts,
            truncation, minimal_entries, cursor, next_record_minimum,
            budget_bytes, minimum_legal, status, budget_satisfied, exception)
        return _finalize(envelope)

    if not candidates:
        value = 0
        probe = None
        for _ in range(_FINALIZE_LIMIT):
            probe = minimal_envelope(value, STATUS_EMPTY, True, None)
            measured = canonical_bytes(probe)
            if measured == value:
                break
            value = measured
        else:
            raise RuntimeError("minimum_legal_bytes fixed point did not converge")
        minimum_legal = value
        if budget_bytes >= minimum_legal:
            return probe
        exception = {"requested_bytes": budget_bytes,
                     "minimum_legal_bytes": minimum_legal,
                     "serialized_bytes": 0, "reason": REASON_BELOW_MINIMUM}
        return minimal_envelope(minimum_legal, STATUS_BUDGET_INSUFFICIENT,
                                False, exception)

    def next_record_probe(minimum_legal: int, position: int) -> dict:
        """Envelope that delivers exactly the next omitted record: its byte
        size is the minimum budget needed to make progress at ``position``."""
        entry = minimal_omitted[position]
        end = position + 1
        more = end < len(minimal_omitted)
        return minimal_envelope(
            minimum_legal, STATUS_BUDGET_FORCED_MINIMAL, True, None,
            page=[entry], returned=1,
            cursor={"offset": end, "input_digest": digest} if more else None,
            next_offset=end if more else None, flagged=True)

    # MLR fixed point: minimum_legal_bytes is the canonical size of the
    # minimal legal response; that response withholds the pagination cursor
    # (zero-progress rule) and states next_record_minimum_bytes, which is
    # itself measured against the same number - both resolve together.
    minimum_legal = 0
    for _ in range(_FINALIZE_LIMIT):
        next_min = (canonical_bytes(next_record_probe(minimum_legal, 0))
                    if minimal_omitted else None)
        floor = minimal_envelope(
            minimum_legal, STATUS_BUDGET_FORCED_MINIMAL, True, None,
            next_record_minimum=next_min, page=[], returned=0, cursor=None,
            next_offset=0 if minimal_omitted else None)
        measured = canonical_bytes(floor)
        if measured == minimum_legal:
            break
        minimum_legal = measured
    else:
        raise RuntimeError("minimum_legal_bytes fixed point did not converge")
    next_min_at_cursor = (
        canonical_bytes(next_record_probe(minimum_legal, cursor_offset))
        if minimal_omitted and cursor_offset < len(minimal_omitted) else None)

    if budget_bytes < minimum_legal:
        exception = {"requested_bytes": budget_bytes,
                     "minimum_legal_bytes": minimum_legal,
                     "serialized_bytes": 0, "reason": REASON_BELOW_MINIMUM}
        return minimal_envelope(
            minimum_legal, STATUS_BUDGET_INSUFFICIENT, False, exception,
            next_record_minimum=next_min_at_cursor, page=[], returned=0,
            cursor=None,
            next_offset=cursor_offset if minimal_omitted else None)

    # ---- normal path: requested >= minimum legal ----------------------------------
    kept: set[int] = set(range(len(units)))
    kept_slices: set[str] = set(slice_store)
    slices_status = dict(default_status)
    omitted_full: list[dict] = []
    omitted_slice_count = 0

    def build(kept_units: set[int], kept_slice_set: set[str],
              omitted_list: list[dict], slice_omissions: int,
              page: list[dict], next_offset: int | None,
              next_record_minimum: int | None, status: str,
              cursor: dict | None, flagged: bool) -> dict:
        truncation = truncation_of(len(omitted_list), len(page),
                                   next_offset, flagged)
        entries = continuation_entries_of(kept_units, kept_slice_set)
        envelope = _envelope(
            units, unit_slice_ids, slice_store, kept_units, kept_slice_set,
            slices_status, page,
            counts_of(omitted_list, slice_omissions), truncation, entries,
            cursor, next_record_minimum, budget_bytes, minimum_legal,
            status, True, None)
        return _finalize(envelope)

    def content_status_now() -> str:
        trimmed = bool(omitted_full) or bool(omitted_slice_count)
        minimal_delivery = (trimmed and kept <= primary_set and not any(
            kept_slices.intersection(unit_slice_ids[index]) for index in kept))
        return (STATUS_BUDGET_FORCED_MINIMAL if minimal_delivery
                else STATUS_AVAILABLE)

    def one_record_probe(ordered: list[dict], position: int,
                         status: str) -> dict:
        end = position + 1
        more = end < len(ordered)
        return build(
            kept, kept_slices, ordered, omitted_slice_count,
            [ordered[position]], end if more else None, None, status,
            {"offset": end, "input_digest": digest} if more else None, True)

    def zero_progress_shape() -> dict:
        """Envelope shape when no further omitted record fits the budget: the
        cursor is withheld (no zero-progress loop) and the minimum budget for
        the next record is stated."""
        ordered = sorted(omitted_full, key=lambda item: item["_index"])
        status = content_status_now()
        if cursor_offset < len(ordered):
            next_minimum = canonical_bytes(one_record_probe(
                ordered, cursor_offset, status))
            return build(kept, kept_slices, ordered, omitted_slice_count, [],
                         cursor_offset, next_minimum, status, None, True)
        return build(kept, kept_slices, ordered, omitted_slice_count, [], None,
                     None, status, None,
                     bool(ordered) or bool(omitted_slice_count)
                     or cursor_offset > 0)

    while canonical_bytes(zero_progress_shape()) > budget_bytes and kept:
        progress = False
        for index in droppable_order:
            if index in kept:
                kept.discard(index)
                omitted_full.append({"identity": _light_identity(units[index]),
                                     "reason": "budget_unit",
                                     "_index": index})
                progress = True
                break
        if progress:
            continue
        for index in primary:
            removed = kept_slices.intersection(unit_slice_ids[index])
            if removed:
                kept_slices -= removed
                slices_status[index] = "omitted_by_budget"
                omitted_slice_count += len(removed)
                progress = True
                break
        if not progress:
            break

    # Omitted list presented in INPUT candidate order (A1.3 pagination order).
    omitted_full.sort(key=lambda item: item["_index"])
    output_omitted = [{"identity": item["identity"], "reason": item["reason"]}
                      for item in omitted_full]
    total_omitted = len(output_omitted)
    content_status = content_status_now()

    # Phase 2: pagination (deterministic, input order, no repeats/skips).
    page: list[dict] = []
    next_record_minimum: int | None = None
    next_offset: int | None = None
    cursor: dict | None = None
    if cursor_offset < total_omitted:
        for entry in output_omitted[cursor_offset:]:
            trial = page + [entry]
            end = cursor_offset + len(trial)
            trial_cursor = ({"offset": end, "input_digest": digest}
                            if end < total_omitted else None)
            trial_envelope = build(kept, kept_slices, output_omitted,
                                   omitted_slice_count, trial, end, None,
                                   content_status, trial_cursor, True)
            if canonical_bytes(trial_envelope) <= budget_bytes:
                page = trial
                continue
            break
        if page:
            end = cursor_offset + len(page)
            next_offset = end if end < total_omitted else None
            cursor = ({"offset": end, "input_digest": digest}
                      if next_offset is not None else None)
        else:
            next_record_minimum = canonical_bytes(one_record_probe(
                output_omitted, cursor_offset, content_status))
            next_offset = cursor_offset
            cursor = None

    flagged = bool(output_omitted) or bool(omitted_slice_count) \
        or cursor_offset > 0 or (next_offset is not None)
    return build(kept, kept_slices, output_omitted, omitted_slice_count, page,
                 next_offset, next_record_minimum, content_status, cursor,
                 flagged)
