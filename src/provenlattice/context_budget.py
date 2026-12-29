"""Candidate-level context budget control and source slicing (PL-03, A1 amended).

Implements the Owner-approved Contract Amendment A1 (D1-D6) for #230, including
the R1-R6 defect fixes from the independent CHANGES_REQUIRED review.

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
    Every normal-path response satisfies ``serialized_bytes <=
    requested_bytes``: pagination trials and the final envelope are built by
    the SAME envelope constructor (R1), and the final response is re-checked
    before it is returned.

Omission accounting (D2):
    ``omitted_count``           candidates not delivered for any reason
    ``omitted_by_budget_count`` candidates not delivered because of budget
    ``omitted_slice_count``     distinct source slices of retained candidates
                                dropped because of budget (unique slice ids;
                                a shared omitted slice counts once)
    ``dedup_slice_count``       duplicate slice references collapsed; a
                                separate statistic, never converted into a
                                candidate omission count.
    Primary identity never enters the candidate omission lists/counts (D5).

Continuation (D4, ruling B / R6):
    ``continuation = {"entries": [...], "cursor": {...}|null,
    "next_record_minimum_bytes": int|null}``.
    - ``entries`` carry the primary source recovery command.  A candidate with
      a real ``symbol_id`` is recovered BY THAT IDENTITY:
      ``task-context <symbol_id>`` (``query._resolve_candidates`` matches node
      ids first) - never by the short name, so same-name symbols in different
      files/classes cannot be silently mis-bound.  When the caller supplies
      ``symbol_validity`` and the id is not present in the graph the entry is
      ``{"status": "unavailable", "reason": "symbol_id_not_found"}``; a
      file-only candidate uses ``retrieval <file> --mode path``; a candidate
      with no unique identity is ``{"status": "ambiguous", ...}``.  Available
      entries carry ``"status": "available"``.
    - ``cursor`` = ``{"offset": int, "input_digest": sha256}`` paginates the
      deterministic omitted-candidate list in INPUT candidate order.  Callers
      pass ``omitted_cursor`` back; a digest or offset mismatch is rejected
      with ``ValueError`` (fail-closed).  The digest binds every input that
      affects assembly, ordering, content, pagination or continuation
      identity (R5; round 3): candidate identity sequence and order,
      ``entry_source``, effective ``definition_flag``, effective
      ``symbol_validity``, ``text_windows`` content and positions, delivered
      slice content digests AND effective byte coordinates
      (``start_byte``/``end_byte`` of every computed slice),
      ``primary_identities``, budget and snapshot.  An unrelated append that
      leaves delivered content, coordinates and pagination unchanged keeps
      the digest (the cursor stays valid).
    - ``next_record_minimum_bytes`` (R2; round 3) is the smallest budget at
      which the BLOCKED TARGET - the omitted candidate identity at the
      current cursor offset - is actually obtainable after re-issuing the
      query at that budget (fresh, offset 0) and paginating legally (the
      target is delivered as a full unit or appears in an obtained omitted
      page; obtaining some other record is NOT success).  Candidates are
      verified against the real re-assembly (never an unverified estimate),
      with a bounded refinement and a bounded descent; the solver does not
      assume monotonicity.  Candidates come from the current trim state
      (alone-trial page route at the target position, the zero-progress size,
      the recorded pre-drop size for the unit route - re-measured at the
      candidate budget's OWN digit width with a bounded fixed point from the
      pre-drop state snapshot, and the minimal-state page route).  Trim
      states are cached within one call by (budget, embed digit count) and
      are cursor-offset independent, so the solver walk and the post-solve
      re-run do not re-run the whole pipeline for an already computed state.
    - Cursor validity is bound to the budget: after changing the budget the
      old cursor is rejected (digest mismatch); re-issue the query without a
      cursor and paginate from offset 0 under the new budget.

Slices (ruling C/E / R4):
    Slice id = ``slice:<file>:<start>:<end>:<content-sha8>``: a slice is shared
    only when position AND content are identical; same position with different
    content yields distinct ids (never silently overwritten).  A slice with an
    existing id but different content raises a consistency error.
    ``start_byte`` is inclusive and ``end_byte`` exclusive, expressed in
    ORIGINAL-FILE UTF-8 byte coordinates: the byte range always points at the
    real bytes of the source file (CRLF keeps its 2-byte line terminators in
    the interior of the slice; the terminator of the LAST slice line is NOT
    part of the range; a slice's end with no trailing newline is EOF).
    Line splitting is by ``\\n`` only (a trailing ``\\r`` belongs to the
    terminator, never to a line's content), so form feeds and other Unicode
    separators never shift line numbers.  ``slices_status`` per retained unit:
    ``included`` / ``omitted_by_budget`` / ``unavailable`` (missing file,
    unreadable, invalid range, or outside the repository scope - never
    mislabelled as a budget omission).  Source reads stay inside ``repo_root``
    and, when the caller supplies ``allowed_files`` (the graph ``files``
    inventory), only that inventory.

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
_CHAIN_LIMIT = 64


def canonical_serialize(value) -> str:
    """Deterministic canonical JSON (key order sorted, compact, UTF-8)."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def canonical_bytes(value) -> int:
    return len(canonical_serialize(value).encode("utf-8"))


def _normalize_path(path) -> str:
    return (path or "").replace("\\", "/")


# -- source reading and slices ----------------------------------------------------

def _inside_root(root: Path, relative: str) -> bool:
    """Path confinement: the source read must stay inside the repository."""
    try:
        resolved_root = root.resolve()
        target = (root / relative).resolve()
    except (OSError, ValueError):
        return False
    return target == resolved_root or resolved_root in target.parents


def _read_source(root: Path, relative: str, allowed: set[str] | None
                 ) -> tuple[list[str], list[int], list[int]] | None:
    """Read original source bytes within the scope.

    Returns ``(contents, starts, ends)``:
    - ``contents[i]``  text of line i (1-based), trailing ``\\r`` removed;
    - ``starts[i]``    original-file byte offset of line i's first byte;
    - ``ends[i]``      original-file byte offset just past line i's content
                       (exclusive; the line terminator - ``\\n`` or ``\\r\\n`` -
                       is NOT included, while terminators of interior lines
                       are accounted with their original byte width).
    Lines are split on ``\\n`` only.  ``None`` when unavailable.
    """
    if not relative or not _inside_root(root, relative):
        return None
    if allowed is not None and relative not in allowed:
        return None
    try:
        raw = (root / relative).read_bytes()
    except OSError:
        return None
    parts = raw.split(b"\n")
    if parts and parts[-1] == b"":
        parts.pop()  # a trailing newline does not create a phantom last line
    contents: list[str] = []
    starts: list[int] = []
    ends: list[int] = []
    offset = 0
    for part in parts:
        content = part[:-1] if part.endswith(b"\r") else part
        starts.append(offset)
        ends.append(offset + len(content))
        contents.append(content.decode("utf-8", "replace"))
        offset += len(part) + 1
    return contents, starts, ends


def _slice_id(file: str, start: int, end: int, lines: list[dict]) -> str:
    digest = hashlib.sha256("\n".join(item["text"] for item in lines)
                             .encode("utf-8")).hexdigest()[:8]
    return f"slice:{file}:{start}:{end}:{digest}"


def _build_slices(candidate: dict, root: Path | None,
                  allowed: set[str] | None,
                  source_cache: dict | None = None) -> list[dict]:
    """Derive bound source slices for one candidate (position + content ids).

    Priority: explicit ``text_windows`` (13-line windows produced by PL-01),
    then the symbol span (60-line bound).  Byte offsets are original-file
    UTF-8 coordinates (R4).  Unavailable source yields ``[]``.  ``source_cache``
    is an optional per-call cache keyed by normalized file path so one
    assembly pass reads a file once even when several candidates share it.
    """
    file = _normalize_path(candidate.get("file"))
    if not file or root is None:
        return []
    if source_cache is not None and file in source_cache:
        source = source_cache[file]
    else:
        source = _read_source(root, file, allowed)
        if source_cache is not None:
            source_cache[file] = source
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
        if source is not None and end <= len(source[0]):
            start_byte = source[1][start - 1]
            end_byte = source[2][end - 1]
        slices.append({"slice_id": _slice_id(file, start, end, items),
                       "file": file, "start_line": start, "end_line": end,
                       "start_byte": start_byte, "end_byte": end_byte,
                       "source": "text", "lines": items})
    if slices:
        return slices
    if source is None:
        return []
    contents, starts, ends = source
    start = candidate.get("start_line")
    end = candidate.get("end_line")
    if start is None or end is None:
        return []
    try:
        start, end = int(start), int(end)
    except (TypeError, ValueError):
        return []
    start = max(start, 1)
    end = min(max(end, start), len(contents))
    end = min(end, start + GRAPH_SLICE_MAX_LINES - 1)
    if end < start:
        return []
    items = [{"n": number, "text": contents[number - 1]}
             for number in range(start, end + 1)]
    slices.append({"slice_id": _slice_id(file, start, end, items),
                   "file": file, "start_line": start, "end_line": end,
                   "start_byte": starts[start - 1], "end_byte": ends[end - 1],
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


def _continuation_for(nav: dict, symbol_validity: dict | None = None) -> dict:
    """Traceable continuation executable against the real CLI contract.

    Symbol candidates are restored BY THEIR symbol_id (R6): the query layer
    resolves ``task-context <symbol_id>`` by node id first, so same-name
    symbols in different files/classes can never be silently mis-bound.  An
    explicitly invalid symbol id is expressed as ``unavailable``; a file
    candidate (no symbol id - never forged) uses the retrieval path contract;
    a candidate without a unique identity is ``ambiguous``.
    """
    symbol_id = nav.get("symbol_id")
    if symbol_id:
        if symbol_validity is not None and symbol_validity.get(symbol_id) is False:
            return {"status": "unavailable", "reason": "symbol_id_not_found"}
        return {"command": "task-context", "args": {"symbol": symbol_id},
                "status": "available"}
    if nav.get("file"):
        return {"command": "retrieval",
                "args": {"task_text": nav["file"], "mode": "path"},
                "status": "available"}
    return {"status": "ambiguous", "reason": "no_unique_identity"}


def _text_windows_key(candidate: dict) -> list:
    """Assembly-affecting projection of text_windows (content + positions)."""
    out = []
    for window in candidate.get("text_windows") or []:
        try:
            start = int(window.get("start_line") or 0)
            end = int(window.get("end_line") or 0)
        except (TypeError, ValueError):
            start, end = 0, 0
        lines = [[int(item.get("n") or 0), str(item.get("text") or "")]
                 for item in (window.get("lines") or [])]
        out.append([start, end, lines])
    return out


def _input_digest(candidates: list[dict], budget_bytes: int, protected: set,
                  snapshot: str, *, units: list[dict],
                  all_slices: list[list[dict]],
                  definition_flags: dict | None,
                  symbol_validity: dict | None = None) -> str:
    """SHA-256 over every input that affects assembly/pagination (R5 / round 3).

    Binds: candidate identity + order, entry_source, effective
    definition_flag, effective symbol_validity, text_windows content/positions,
    delivered slice content digests AND effective byte coordinates
    (start_byte/end_byte of every computed slice), primary identities, budget
    and snapshot.  All values are already computed (no extra source reads).
    """
    identities = []
    for index, candidate in enumerate(candidates):
        symbol_id = candidate.get("symbol_id")
        flag = None
        if symbol_id is not None and definition_flags is not None \
                and symbol_id in definition_flags:
            flag = bool(definition_flags[symbol_id])
        validity = None
        if symbol_id is not None and symbol_validity is not None:
            if symbol_id in symbol_validity:
                validity = bool(symbol_validity[symbol_id])
        identities.append({
            "identity": [
                units[index]["name"], units[index]["kind"], units[index]["file"],
                units[index]["start_line"], units[index]["end_line"],
                units[index]["symbol_id"], units[index]["source"],
                units[index]["rank"]],
            "entry_source": units[index]["entry_source"],
            "definition_flag": flag,
            "symbol_validity": validity,
            "text_windows": _text_windows_key(candidate),
            "slices": [[descriptor["slice_id"], descriptor.get("start_byte"),
                        descriptor.get("end_byte")]
                       for descriptor in all_slices[index]],
        })
    payload = {"candidates": identities, "budget_bytes": budget_bytes,
               "primary_identities": sorted(str(item) for item in protected),
               "snapshot": str(snapshot or "")}
    return hashlib.sha256(canonical_serialize(payload).encode("utf-8")).hexdigest()


# -- envelope construction and fixed point ------------------------------------------

def _finalize(envelope: dict, view=None) -> dict:
    """Resolve ``serialized_bytes`` by a bounded fixed point.

    The byte count includes the ``serialized_bytes`` fields themselves, the
    ``budget`` metadata, ``token_estimate`` and everything else in the final
    object.  Iteration starts from 0; the byte length is monotone in the
    written value, so the sequence converges to the least fixed point.  The
    loop is bounded; failure to converge would be a programming error.

    ``view`` is the optional externally-shaped final object transform
    (``final_view`` of ``assemble_context``): when supplied, the fixed point is
    measured on ``view(envelope)`` so the emitted view - not the internal
    envelope - is what the budget accounts for.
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
        measured = canonical_bytes(view(envelope) if view is not None else envelope)
        if measured == value:
            return envelope
        value = measured
    raise RuntimeError("serialized_bytes fixed point did not converge")


def _envelope(units: list[dict], unit_slice_ids: list[list[str]],
              slice_store: dict[str, dict], kept: set[int],
              kept_slices: set[str], slices_status: dict[int, str],
              page: list[dict], counts: dict, truncation: dict,
              continuation_entries: list[dict], cursor: dict | None,
              next_record_minimum: int | None, requested: int,
              minimum_legal: int, status: str, budget_satisfied: bool,
              exception: dict | None) -> dict:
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
    symbol_validity: dict | None = None,
    final_view=None,
) -> dict:
    """Assemble a candidate delivery under one ``context_budget`` (A1 amended).

    ``candidates`` are ``RetrievalCandidate.to_dict()``-shaped dicts (already
    ranked, deterministic input order).  ``omitted_cursor`` is the stateless
    pagination cursor returned by a previous call.  ``symbol_validity`` maps
    ``symbol_id -> bool`` (whether the id exists in the graph) and drives the
    ``unavailable`` continuation entry for stale ids.  Raises ``ValueError``
    for invalid budgets and for digest / offset cursor mismatches
    (fail-closed).

    ``next_record_minimum_bytes`` (round 3) is the smallest budget at which the
    ACTUAL BLOCKED TARGET - the omitted candidate identity at the current
    cursor offset - can be obtained after re-issuing the query at that budget
    (fresh, offset 0) and paginating legally: either the target is delivered
    as a full unit or it appears in an obtained omitted page.  The value is
    verified against the real re-assembly (never an unverified estimate) and
    has a bounded desc/refinement.  A budget change invalidates the previous
    cursor (the digest binds the budget).

    ``final_view`` (optional callable, PL-02 composite entry): a pure
    envelope -> final-object transform.  When supplied, every budget
    measurement - the ``serialized_bytes`` fixed point, the minimum legal
    response, the trim/guard sizes, pagination trials and the
    ``next_record_minimum_bytes`` solver - is taken on ``final_view(envelope)``
    instead of the internal envelope, so the FINAL externally-shaped object
    (including any wrapper fields) is what respects the budget; the delivered
    result is ``final_view(envelope)`` with ``serialized_bytes`` /
    ``budget.serialized_bytes`` / ``budget.exception.serialized_bytes`` equal
    to its canonical UTF-8 byte count.  ``final_view`` must not mutate the
    envelope.  When ``None`` (default) the #230 behavior is unchanged.
    """
    if not isinstance(budget_bytes, int) or isinstance(budget_bytes, bool):
        raise ValueError("budget_bytes must be an int")
    if budget_bytes < 0:
        raise ValueError("budget_bytes must be >= 0")
    if candidates is None:
        raise ValueError("candidates must be a list")
    if final_view is not None and not callable(final_view):
        raise ValueError("final_view must be callable")
    root = Path(repo_root) if repo_root else None
    protected = set(primary_identities)
    allowed = None if allowed_files is None else {
        _normalize_path(str(item)) for item in allowed_files}

    def measure(value: dict) -> int:
        return canonical_bytes(final_view(value) if final_view is not None else value)

    def present(envelope: dict) -> dict:
        return final_view(envelope) if final_view is not None else envelope

    # ---- units, slices (R4 original byte coordinates) -----------------------------
    units: list[dict] = []
    unit_slice_ids: list[list[str]] = []
    primary: list[int] = []
    all_slices: list[list[dict]] = []
    source_cache: dict = {}
    for candidate in candidates:
        nav = _nav_of(candidate, definition_flags)
        units.append(nav)
        all_slices.append(_build_slices(candidate, root, allowed, source_cache))
        unit_slice_ids.append([descriptor["slice_id"]
                               for descriptor in all_slices[-1]])
        is_primary = (nav["rank"] == 1 or nav["symbol_id"] in protected
                      or nav["file"] in protected or nav["name"] in protected)
        if is_primary:
            primary.append(len(units) - 1)

    # Content-addressed slice pool: sharing happens only for identical
    # position AND content; distinct content at the same position stays
    # distinct, never silently merged, and an id/content mismatch is loud.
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
                raise RuntimeError(
                    f"slice id content consistency violation: {descriptor['slice_id']}")
    distinct_ids = {slice_id for ids in unit_slice_ids for slice_id in ids}
    total_references = sum(len(ids) for ids in unit_slice_ids)
    dedup_slice_count = total_references - len(distinct_ids)

    # ---- input digest (R5) and cursor validation ----------------------------------
    digest = _input_digest(candidates, budget_bytes, protected, snapshot,
                           units=units, all_slices=all_slices,
                           definition_flags=definition_flags,
                           symbol_validity=symbol_validity)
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

    primary_set = set(primary)
    droppable_order = sorted(
        (index for index in range(len(units)) if index not in primary_set),
        key=lambda index: (-units[index]["rank"], units[index]["name"]))

    def counts_of(omitted_list: list[dict], omitted_slices: int) -> dict:
        return {"omitted_count": len(omitted_list),
                "omitted_by_budget_count": sum(
                    1 for item in omitted_list
                    if item["reason"] == "budget_unit"),
                "omitted_slice_count": omitted_slices,
                "dedup_slice_count": dedup_slice_count}

    def truncation_of(total: int, returned: int, next_offset: int | None,
                      flagged: bool) -> dict:
        return {"truncated": flagged,
                "omitted_by_budget": {"returned": returned, "total": total},
                "next_offset": next_offset}

    # R3: every retained unit's slice status is DERIVED from the kept slices,
    # so a shared slice dropped by budget marks ALL associated candidates.
    def statuses_for(kept_units: set[int], kept_slice_set: set[str]) -> dict[int, str]:
        status: dict[int, str] = {}
        for index in kept_units:
            ids = unit_slice_ids[index]
            if not ids:
                status[index] = "unavailable"
            elif kept_slice_set.intersection(ids):
                status[index] = "included"
            else:
                status[index] = "omitted_by_budget"
        return status

    def continuation_entries_for(kept_units: set[int],
                                 kept_slice_set: set[str]) -> list[dict]:
        entries: list[dict] = []
        for index in primary:
            if index in kept_units and unit_slice_ids[index] \
                    and not kept_slice_set.intersection(unit_slice_ids[index]):
                entries.append(_continuation_for(units[index], symbol_validity))
        return entries

    def content_status_of(kept_units: set[int], kept_slice_set: set[str],
                          omitted_list: list[dict], omitted_slices: int) -> str:
        trimmed = bool(omitted_list) or bool(omitted_slices)
        minimal_delivery = (trimmed and kept_units <= primary_set and not any(
            kept_slice_set.intersection(unit_slice_ids[index])
            for index in kept_units))
        return (STATUS_BUDGET_FORCED_MINIMAL if minimal_delivery
                else STATUS_AVAILABLE)

    # ---- the single envelope constructor (R1: trials and final share it) ----------
    def state_envelope(kept_units: set[int], kept_slice_set: set[str],
                       ordered: list[dict], omitted_slices: int,
                       page: list[dict], next_min: int | None, withhold: bool,
                       status: str, requested: int, minimum_legal: int, *,
                       satisfied: bool = True, exception: dict | None = None,
                       offset: int | None = None) -> dict:
        off = cursor_offset if offset is None else offset
        total = len(ordered)
        end = off + len(page)
        more = end < total
        next_offset = end if more else None
        cursor = None if (withhold or not more) else {
            "offset": end, "input_digest": digest}
        flagged = (bool(ordered) or bool(omitted_slices)
                   or off > 0 or next_offset is not None)
        truncation = truncation_of(total, len(page), next_offset, flagged)
        envelope = _envelope(
            units, unit_slice_ids, slice_store, kept_units, kept_slice_set,
            statuses_for(kept_units, kept_slice_set), page,
            counts_of(ordered, omitted_slices), truncation,
            continuation_entries_for(kept_units, kept_slice_set), cursor,
            next_min, requested, minimum_legal, status, satisfied, exception)
        return _finalize(envelope, final_view)

    # ---- minimal legal response data -----------------------------------------------
    minimal_kept = set(primary)
    minimal_omitted = [{"identity": _light_identity(units[index]),
                        "reason": "budget_unit", "_index": index}
                       for index in sorted(
                           (i for i in range(len(units)) if i not in primary_set))]
    minimal_omitted_slice_count = len({slice_id for index in primary
                                      for slice_id in unit_slice_ids[index]})
    if cursor_offset > len(minimal_omitted):
        raise ValueError("omitted_cursor offset out of range")

    def mlr_for(requested: int, embed_next: int | None,
                offset: int | None = None) -> int:
        """Minimum legal response bytes (fixed point over the number itself)."""
        m = 0
        for _ in range(_FINALIZE_LIMIT):
            probe = state_envelope(
                minimal_kept, set(), minimal_omitted,
                minimal_omitted_slice_count, [], embed_next, True,
                STATUS_BUDGET_FORCED_MINIMAL, requested, m, offset=offset)
            measured = measure(probe)
            if measured == m:
                return m
            m = measured
        raise RuntimeError("minimum_legal_bytes fixed point did not converge")

    if not candidates:
        value = 0
        probe = None
        for _ in range(_FINALIZE_LIMIT):
            probe = state_envelope(
                minimal_kept, set(), minimal_omitted,
                minimal_omitted_slice_count, [], None, True, STATUS_EMPTY,
                budget_bytes, value)
            measured = measure(probe)
            if measured == value:
                break
            value = measured
        else:
            raise RuntimeError("minimum_legal_bytes fixed point did not converge")
        minimum_legal = value
        if budget_bytes >= minimum_legal:
            return present(probe)
        exception = {"requested_bytes": budget_bytes,
                     "minimum_legal_bytes": minimum_legal,
                     "serialized_bytes": 0, "reason": REASON_BELOW_MINIMUM}
        return present(state_envelope(
            minimal_kept, set(), minimal_omitted,
            minimal_omitted_slice_count, [], None, True,
            STATUS_BUDGET_INSUFFICIENT, budget_bytes, minimum_legal,
            satisfied=False, exception=exception))

    # T0: one-record trial size at the minimal legal state (seed / digit proxy).
    t0: int | None = None
    if minimal_omitted:
        seed = state_envelope(
            minimal_kept, set(), minimal_omitted, minimal_omitted_slice_count,
            [minimal_omitted[0]], None, False, STATUS_BUDGET_FORCED_MINIMAL,
            budget_bytes, 0)
        t0 = measure(seed)

    # ---- state cache + trim (round-3: computed once per (budget, embed
    # digit-count, offset); reused by the solver walk and the post-solve re-run)
    _cache: dict = {}

    def _digits(value: int | None):
        return None if value is None else len(str(value))

    def trim_state(budget: int, embed_next: int | None) -> dict:
        """Trim at ``budget``; the state is independent of the cursor offset.

        The trim measurement always uses the cursor offset 0 envelope shape with
        the given embed value (its digit width enters the canonical bytes), so
        every pagination page at this budget reuses ONE computed state; the
        final per-offset envelope is re-measured by the callers (R1 guard).
        """
        embed = embed_next if embed_next is not None else t0
        key = ("trim", budget, _digits(embed))
        cached = _cache.get(key)
        if cached is not None:
            return cached
        ml = mlr_for(budget, embed, 0)
        kept = set(range(len(units)))
        kept_slices = set(slice_store)
        omitted: list[dict] = []
        omitted_slices = 0
        z_before_drop: dict[int, int] = {}
        drop_snapshots: dict[int, tuple] = {}

        def status_now() -> str:
            return content_status_of(kept, kept_slices, omitted, omitted_slices)

        def zero_size() -> int:
            ordered = sorted(omitted, key=lambda item: item["_index"])
            nm = embed if ordered else None
            env = state_envelope(
                kept, kept_slices, ordered, omitted_slices, [], nm, True,
                status_now(), budget, ml, offset=0)
            return measure(env)

        z = zero_size()
        while z > budget and kept:
            progress = False
            for index in droppable_order:
                if index in kept:
                    z_before_drop.setdefault(index, z)
                    drop_snapshots.setdefault(index, (
                        frozenset(kept), frozenset(kept_slices),
                        tuple(sorted(omitted, key=lambda item: item["_index"])),
                        omitted_slices, status_now()))
                    kept.discard(index)
                    omitted.append({"identity": _light_identity(units[index]),
                                    "reason": "budget_unit", "_index": index})
                    progress = True
                    break
            if progress:
                z = zero_size()
                continue
            for index in primary:
                removed = kept_slices.intersection(unit_slice_ids[index])
                if removed:
                    kept_slices -= removed
                    omitted_slices += len(removed)
                    progress = True
                    break
            if not progress:
                break
            z = zero_size()
        ordered = sorted(omitted, key=lambda item: item["_index"])
        state = {"kept": kept, "kept_slices": kept_slices, "ordered": ordered,
                 "omitted_slices": omitted_slices, "status": status_now(),
                 "ml": ml, "z": z, "z_before_drop": z_before_drop,
                 "drop_snapshots": drop_snapshots}
        _cache[key] = state
        return state

    def run_pipeline(budget: int, embed_next: int | None, offset: int) -> tuple[dict, dict]:
        """Paginate the (cached, offset-independent) trim state at ``budget``.

        ``embed_next`` is the next_record_minimum value written into
        zero-progress envelopes (the digit width is used for trimming; when
        None the trim uses the t0 digit proxy and no unverified estimate is
        reported).
        """
        state = trim_state(budget, embed_next)
        kept = set(state["kept"])
        kept_slices = set(state["kept_slices"])
        ordered = list(state["ordered"])
        omitted_slices = state["omitted_slices"]
        status = state["status"]
        ml = state["ml"]
        total = len(ordered)
        page: list[dict] = []
        if offset < total:
            for entry in ordered[offset:]:
                trial = page + [entry]
                env = state_envelope(
                    kept, kept_slices, ordered, omitted_slices, trial, None,
                    False, status, budget, ml, offset=offset)
                if measure(env) <= budget:
                    page = trial
                    continue
                break

        def next_min_now() -> int | None:
            # embed_next is the verified minimum (or the t0 digit proxy during
            # an unsolved measurement pass); never an unverified estimate
            return embed_next

        def final_envelope() -> dict:
            more = offset + len(page) < total
            next_min = next_min_now() if (not page and more) else None
            return state_envelope(
                kept, kept_slices, ordered, omitted_slices, page, next_min,
                withhold=(not page and more), status=status, requested=budget,
                minimum_legal=ml, offset=offset)

        final = final_envelope()
        # R1 guard: re-measure the final envelope; fall back (drop page records,
        # then trim content) until it fits or no further fallback is possible.
        guard = 0
        while measure(final) > budget and guard < (len(units) + len(page) + 4):
            guard += 1
            if page:
                page.pop()
            else:
                progress = False
                for index in droppable_order:
                    if index in kept:
                        kept.discard(index)
                        omitted.append({"identity": _light_identity(units[index]),
                                        "reason": "budget_unit", "_index": index})
                        progress = True
                        break
                if not progress:
                    for index in primary:
                        removed = kept_slices.intersection(unit_slice_ids[index])
                        if removed:
                            kept_slices -= removed
                            omitted_slices += len(removed)
                            progress = True
                            break
                if not progress:
                    break
                ordered = sorted(omitted, key=lambda item: item["_index"])
                total = len(ordered)
                status = content_status_of(kept, kept_slices, omitted, omitted_slices)
            final = final_envelope()
        return final, state

    # ---- R2 round 3: target-identity-aware minimum deliverable budget ------------
    def _unit_identities(kept: set) -> list[dict]:
        return [_light_identity(units[index]) for index in kept]

    def obtain_at(x: int, target: dict) -> bool:
        """Fresh re-issue at budget x: is ``target`` (light identity) obtainable?

        Either delivered as a full unit or reached in a legal pagination walk.
        """
        if x < 1:
            return False
        if x < mlr_for(x, t0, 0):
            return False
        offset = 0
        guard = 0
        first = True
        while guard <= len(units) + 3:
            guard += 1
            final, state = run_pipeline(x, t0, offset)
            if first:
                if any(_light_identity(units[index]) == target for index in state["kept"]):
                    return True
                first = False
            if any(entry["identity"] == target for entry in final["omitted_by_budget"]):
                return True
            cursor = final["continuation"]["cursor"]
            if cursor is None:
                return False
            offset = cursor["offset"]
        return False

    def _target_position(ordered: list[dict], target: dict) -> int | None:
        for j, entry in enumerate(ordered):
            if entry["identity"] == target:
                return j
        return None

    def _needed_at_state(x: int, state: dict, target: dict) -> int | None:
        """Budget needed to walk to ``target`` at the trim state of budget x."""
        p = _target_position(state["ordered"], target)
        if p is None:
            return None
        kept, kept_slices = set(state["kept"]), set(state["kept_slices"])
        ordered = state["ordered"]
        oms = state["omitted_slices"]
        need = 0
        for j in range(0, p + 1):
            size = measure(state_envelope(
                kept, kept_slices, ordered, oms, [ordered[j]], None, False,
                state["status"], x, state["ml"], offset=j))
            need = max(need, size)
        return need

    def _descent(x: int, target: dict) -> int:
        steps = 0
        while steps < 8 and x - 1 > 0:
            if not obtain_at(x - 1, target):
                break
            x -= 1
            steps += 1
        return x

    def solve_target_minimum(target: dict, state: dict) -> int | None:
        """Smallest budget at which ``target`` is actually obtainable (verified).

        Candidates come from the current trim state (alone-trial page route at
        the target position; the zero-progress size; the recorded "before the
        target unit was dropped" size for the unit route).  Candidates are
        verified with the real fresh re-assembly; a bounded refinement and a
        bounded descent close digit/non-monotone gaps.  Returns None when no
        verified budget is found (never an unverified estimate).
        """
        ordered = state["ordered"]
        p = _target_position(ordered, target)
        if p is None:
            return None
        kept, kept_slices = state["kept"], state["kept_slices"]
        oms = state["omitted_slices"]
        # representative request/minimum-legal magnitudes for candidate sizing:
        # keep the digit width close to the eventual answer (digit width enters
        # the canonical bytes) without assuming anything unverified - every
        # candidate is still verified with the real re-assembly below.
        ref_req = budget_bytes
        if t0 is not None and len(str(ref_req)) != len(str(t0)):
            ref_req = t0
        ref_ml = state.get("ml") or mlr_for(ref_req, t0, 0)
        candidates: set[int] = set()
        page_route = 0
        for j in range(0, p + 1):
            # entry j is delivered as a single-record page at cursor offset j
            size = measure(state_envelope(
                kept, kept_slices, ordered, oms, [ordered[j]], None, False,
                state["status"], ref_req, ref_ml, offset=j))
            page_route = max(page_route, size)
        candidates.add(page_route)
        if state.get("z"):
            candidates.add(int(state["z"]))
        target_unit = ordered[p]["_index"]
        if target_unit in state.get("z_before_drop", {}):
            candidates.add(int(state["z_before_drop"][target_unit]))
        # full-unit-route boundary ("the target is kept as a unit at budget X"):
        # the size recorded during trimming carries the OLD request's digit
        # width.  Re-measure the pre-drop state's zero-progress envelope at the
        # candidate budget's OWN digit width (requested_bytes / minimum_legal
        # bytes and every count field come from the real envelope) with a
        # bounded fixed point, and add the converged boundary as a candidate.
        snapshot = state.get("drop_snapshots", {}).get(target_unit)
        if snapshot is not None and target_unit in state.get("z_before_drop", {}):
            kept_u, kept_s_u, ordered_u, oms_u, status_u = snapshot
            c = int(state["z_before_drop"][target_unit])
            seen_c: set[int] = set()
            for _ in range(8):
                if c <= 0 or c in seen_c:
                    break
                seen_c.add(c)
                ml_c = mlr_for(c, t0, 0)
                measured = measure(state_envelope(
                    kept_u, kept_s_u, list(ordered_u), oms_u, [], t0, True,
                    status_u, c, ml_c, offset=0))
                if measured == c:
                    break
                c = measured
            if c > 0:
                candidates.add(c)
        # page route from the minimal legal state: the target may sit at a
        # different (later) position in the minimal-state omitted list, so a
        # budget below the current state's page_route can deliver it there.
        p_min = _target_position(minimal_omitted, target)
        if p_min is not None:
            ref_ml_min = mlr_for(ref_req, t0, 0)
            a_min = 0
            for j in range(0, p_min + 1):
                size = measure(state_envelope(
                    minimal_kept, set(), minimal_omitted,
                    minimal_omitted_slice_count, [minimal_omitted[j]], None,
                    False, STATUS_BUDGET_FORCED_MINIMAL, ref_req, ref_ml_min,
                    offset=j))
                a_min = max(a_min, size)
            candidates.add(a_min)
        ordered_cands = sorted(c for c in candidates if c > 0)
        tried: set[int] = set()
        if not ordered_cands:
            return None
        x = ordered_cands[0]
        for _ in range(24):
            if x <= 0:
                return None
            if x not in tried:
                tried.add(x)
                if obtain_at(x, target):
                    return _descent(x, target)
            ml_x = mlr_for(x, t0, 0)
            if x < ml_x:
                x = ml_x
                continue
            final, state_x = run_pipeline(x, t0, 0)
            need = _needed_at_state(x, state_x, target)
            bigger = [c for c in ordered_cands if c > x]
            nxt_c = bigger[0] if bigger else None
            if need is not None and need > x:
                x = need if (nxt_c is None or need <= nxt_c) else nxt_c
            elif nxt_c is not None:
                x = nxt_c
            else:
                return None
        return None

    # ---- caller budget vs minimum legal response ---------------------------------
    minimum_legal = mlr_for(budget_bytes, t0, cursor_offset)
    if budget_bytes < minimum_legal:
        target = (minimal_omitted[cursor_offset]["identity"]
                  if minimal_omitted and cursor_offset < len(minimal_omitted) else None)
        # the real trim state at this (tiny) budget drops every unit and slice,
        # so it equals the minimal state AND carries the per-unit pre-drop
        # snapshots needed by the full-unit-route candidate
        next_minimum = (solve_target_minimum(target, trim_state(budget_bytes, t0))
                        if target is not None else None)
        if next_minimum is not None:
            minimum_legal = mlr_for(budget_bytes, next_minimum, cursor_offset)
        if budget_bytes < minimum_legal:
            exception = {"requested_bytes": budget_bytes,
                         "minimum_legal_bytes": minimum_legal,
                         "serialized_bytes": 0, "reason": REASON_BELOW_MINIMUM}
            return present(state_envelope(
                minimal_kept, set(), minimal_omitted,
                minimal_omitted_slice_count, [], next_minimum, True,
                STATUS_BUDGET_INSUFFICIENT, budget_bytes, minimum_legal,
                satisfied=False, exception=exception))

    final, state = run_pipeline(budget_bytes, t0, cursor_offset)
    if final["continuation"].get("next_record_minimum_bytes") is not None:
        # zero-progress at the cursor offset: resolve the minimum budget at
        # which the actual BLOCKED TARGET is obtainable.
        ordered = state["ordered"]
        target = ordered[cursor_offset]["identity"] if cursor_offset < len(ordered) else None
        next_minimum = (solve_target_minimum(target, state)
                        if target is not None else None)
        if next_minimum is not None:
            new_mlr = mlr_for(budget_bytes, next_minimum, cursor_offset)
            if budget_bytes < new_mlr:
                exception = {"requested_bytes": budget_bytes,
                             "minimum_legal_bytes": new_mlr,
                             "serialized_bytes": 0, "reason": REASON_BELOW_MINIMUM}
                return present(state_envelope(
                    minimal_kept, set(), minimal_omitted,
                    minimal_omitted_slice_count, [], next_minimum, True,
                    STATUS_BUDGET_INSUFFICIENT, budget_bytes, new_mlr,
                    satisfied=False, exception=exception))
            final, _ = run_pipeline(budget_bytes, next_minimum, cursor_offset)
        else:
            # no verified minimum: do NOT report an unverified estimate
            final = state_envelope(
                set(state["kept"]), set(state["kept_slices"]), state["ordered"],
                state["omitted_slices"], [], None, True, state["status"],
                budget_bytes, state["ml"], offset=cursor_offset)
    return present(final)
