"""Candidate-level context budget control and source slicing (PL-03).

One deterministic pure-function module owns ``context_budget`` for candidate
delivery:

- candidate-level atomic assembly: each unit = light navigation + bound source
  slices; non-primary units are delivered whole or omitted whole;
- source slices live in a deduplicated pool (``slices``) referenced by
  deterministic ``slice:<file>:<start>:<end>`` ids from each unit, so a
  fragment shared by several candidates is delivered exactly once;
- real source slices with exact file + line ranges (60-line bound for graph
  spans, 13-line windows for text matches — frozen bounds);
- declaration/definition distinction preserved via ``definition_flag`` when
  the caller supplies it (never merged or dropped);
- byte-level deduplication of identical slices;
- essential-fact protection: primary candidates' navigation (identity and
  position) is never trimmed;
- explicit ``omitted_by_budget`` entries with identity and reason;
- traceable ``continuation`` entries (command + args only; trimmed content is
  never re-expanded in the output);
- final ``serialized_bytes`` measured on the deterministic payload, and
  ``token_estimate`` (bytes/4, explicitly an estimate — never claimed as
  actual model tokens);
- a legal, explicit structure under arbitrarily small budgets.

The budget applies to a single delivery only — it never becomes an Agent
session budget controller.  No persistence, no wall-clock fields, no external
services.  ``task-context`` V0 keeps its own 6000-byte trimming path; this
module is the single new-path budget owner (no dual-track trimming).
"""

from __future__ import annotations

import json
from pathlib import Path

# Frozen bounds (R6 graph span 60 lines / R8 text window 13 lines).
GRAPH_SLICE_MAX_LINES = 60
TEXT_WINDOW_MAX_LINES = 13
# Follows task-context V0's 6000-byte cap semantics.
DEFAULT_CONTEXT_BUDGET = 6000


def _serialize(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _normalize_path(path: str | None) -> str:
    return (path or "").replace("\\", "/")


def _nav_of(candidate: dict, definition_flags: dict | None) -> dict:
    """Lightweight navigation metadata (identity + position + source)."""
    nav = {
        "name": str(candidate.get("name") or ""),
        "kind": str(candidate.get("kind") or "Symbol"),
        "file": _normalize_path(candidate.get("file")),
        "start_line": candidate.get("start_line"),
        "end_line": candidate.get("end_line"),
        "symbol_id": candidate.get("symbol_id"),
        "source": str(candidate.get("source") or "graph"),
        "rank": int(candidate.get("rank") or 0),
        "entry_source": sorted(str(item) for item in (candidate.get("entry_source") or [])),
    }
    symbol_id = nav["symbol_id"]
    if definition_flags is not None and symbol_id is not None:
        nav["definition_flag"] = bool(definition_flags.get(symbol_id, False))
    return nav


def _build_slices(candidate: dict, repo_root: Path | None) -> list[dict]:
    """Derive bound source slices for one candidate.

    Priority: explicit ``text_windows`` (13-line windows produced by PL-01),
    then the symbol span (file + start/end, 60-line bound).  Reads are
    best-effort: unreadable files yield a nav-only unit.
    """
    file = _normalize_path(candidate.get("file"))
    slices: list[dict] = []
    windows = candidate.get("text_windows") or []
    for window in windows:
        start = int(window.get("start_line") or 0)
        end = int(window.get("end_line") or 0)
        lines = window.get("lines")
        if not lines or not file:
            continue
        if end - start + 1 > TEXT_WINDOW_MAX_LINES:
            end = start + TEXT_WINDOW_MAX_LINES - 1
            lines = lines[:TEXT_WINDOW_MAX_LINES]
        slices.append({"file": file, "start_line": start, "end_line": end,
                       "source": "text",
                       "lines": [{"n": int(item["n"]), "text": str(item["text"])}
                                 for item in lines]})
    if slices or not file or repo_root is None:
        return slices
    start = candidate.get("start_line")
    end = candidate.get("end_line")
    if start is None or end is None:
        return []
    try:
        all_lines = (repo_root / file).read_text(
            encoding="utf-8", errors="replace").splitlines()
    except (OSError, UnicodeError):
        return []
    start = max(int(start), 1)
    end = min(max(int(end), start), len(all_lines))
    end = min(end, start + GRAPH_SLICE_MAX_LINES - 1)
    slices.append({"file": file, "start_line": start, "end_line": end,
                   "source": "graph",
                   "lines": [{"n": number, "text": all_lines[number - 1]}
                             for number in range(start, end + 1)]})
    return slices


def _slice_id(file: str, start: int, end: int) -> str:
    return f"slice:{file}:{start}:{end}"


def _light_identity(nav: dict) -> dict:
    """Traceable light identity for omission records (no content duplication)."""
    return {key: nav[key] for key in
            ("name", "kind", "file", "start_line", "end_line",
             "symbol_id", "source", "rank") if key in nav}


def _continuation_for(nav: dict) -> dict:
    """Traceable continuation: identity -> exact fetch command (no content)."""
    if nav.get("symbol_id"):
        return {"command": "task-context", "args": {"symbol": nav["name"]}}
    if nav.get("file"):
        return {"command": "retrieval", "args": {"file": nav["file"]}}
    return {"command": "retrieval", "args": {"name": nav["name"]}}


def _build_continuation(units: list[dict], unit_slice_ids: list[list[str]],
                        kept: set[int], kept_slices: set[str],
                        primary_set: set[int]) -> list[dict]:
    """Traceable fetch entries for everything omitted: whole units cut by the
    budget, and primary slices cut in the minimal state.  Deduplicated.
    """
    continuation: list[dict] = []
    seen: set[tuple] = set()
    for index in range(len(units)):
        include = index not in kept
        if not include and index in primary_set and unit_slice_ids[index]:
            include = not kept_slices.intersection(unit_slice_ids[index])
        if not include:
            continue
        entry = _continuation_for(units[index])
        marker = (entry["command"], tuple(sorted(entry["args"].items())))
        if marker not in seen:
            seen.add(marker)
            continuation.append(entry)
    return continuation


def assemble_context(
    candidates: list[dict],
    budget_bytes: int = DEFAULT_CONTEXT_BUDGET,
    *,
    repo_root: str | Path = "",
    definition_flags: dict | None = None,
    primary_identities: tuple = (),
) -> dict:
    """Assemble a candidate delivery under one ``context_budget``.

    Deterministic: same inputs produce byte-identical output.  ``candidates``
    are ``RetrievalCandidate.to_dict()``-shaped dicts (already ranked).
    ``primary_identities`` optionally pins additional protected units (by
    ``symbol_id``, ``file``, or ``name``).  The rank-1 candidate is always
    primary.
    """
    if not isinstance(budget_bytes, int) or isinstance(budget_bytes, bool):
        raise ValueError("budget_bytes must be an int")
    if budget_bytes < 0:
        raise ValueError("budget_bytes must be >= 0")
    root = Path(repo_root) if repo_root else None
    protected = set(primary_identities)

    units: list[dict] = []          # nav per candidate (index-aligned)
    unit_slice_ids: list[list[str]] = []
    primary: list[int] = []
    all_slices = [_build_slices(candidate, root) for candidate in candidates]
    for index, candidate in enumerate(candidates):
        nav = _nav_of(candidate, definition_flags)
        is_primary = nav["rank"] == 1 or nav["symbol_id"] in protected \
            or nav["file"] in protected or nav["name"] in protected
        units.append(nav)
        unit_slice_ids.append([_slice_id(d["file"], d["start_line"], d["end_line"])
                               for d in all_slices[index]])
        if is_primary:
            primary.append(index)

    # Byte-level slice deduplication: identical (file, start, end) once, in a
    # shared pool; units reference slices by id ("cross-candidate repeated
    # fragments delivered once").
    slice_store: dict[str, dict] = {}
    for index in range(len(units)):
        for descriptor in all_slices[index]:
            slice_id = _slice_id(descriptor["file"], descriptor["start_line"],
                                 descriptor["end_line"])
            slice_store.setdefault(slice_id, descriptor)

    kept: set[int] = set(range(len(units)))
    omitted: list[dict] = []
    primary_set = set(primary)
    # Trim order: whole non-primary units, rank desc (atomic delivery), then
    # primary slices (essential navigation always retained).
    droppable_order = sorted(
        (index for index in range(len(units)) if index not in primary_set),
        key=lambda index: (-units[index]["rank"], units[index]["name"]))

    def _status_of(kept_units: set[int], kept_slices: set[str],
                   omitted_entries: list[dict]) -> str:
        """Status for a given trim state (also used inside budget measurement)."""
        if not kept_units:
            return "empty" if not units else "budget_forced_minimal"
        if not omitted_entries:
            return "available"
        effective = any(slice_id in kept_slices for index in kept_units
                        for slice_id in unit_slice_ids[index])
        return "trimmed" if effective else "budget_forced_minimal"

    def payload_size(kept_units: set[int], kept_slices: set[str]) -> int:
        envelope = _envelope(units, unit_slice_ids, slice_store, kept_units,
                             kept_slices, omitted,
                             _status_of(kept_units, kept_slices, omitted))
        envelope["continuation"] = _build_continuation(
            units, unit_slice_ids, kept_units, kept_slices, primary_set)
        return len(_serialize(envelope).encode("utf-8"))

    kept_slices: set[str] = set(slice_store)
    while payload_size(kept, kept_slices) > budget_bytes and kept:
        progress = False
        for index in droppable_order:
            if index in kept:
                kept.discard(index)
                omitted.append({"identity": _light_identity(units[index]),
                                "reason": "budget_unit"})
                progress = True
                break
        if progress:
            continue
        # Only primaries left and still over: drop primary slices.
        for index in primary:
            removed = kept_slices.intersection(unit_slice_ids[index])
            if removed:
                kept_slices -= removed
                omitted.append({"identity": _light_identity(units[index]),
                                "reason": "budget_minimal_slice"})
                progress = True
                break
        if not progress:
            break

    status = _status_of(kept, kept_slices, omitted)

    envelope = _envelope(units, unit_slice_ids, slice_store, kept, kept_slices,
                         omitted, status)
    envelope["continuation"] = _build_continuation(
        units, unit_slice_ids, kept, kept_slices, primary_set)
    # serialized_bytes measures the deterministic payload (excluding the two
    # bookkeeping fields themselves, keeping the measurement well-defined).
    payload = json.dumps(
        {key: value for key, value in envelope.items()
         if key not in ("serialized_bytes", "token_estimate")},
        ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    envelope["serialized_bytes"] = len(payload.encode("utf-8"))
    envelope["token_estimate"] = {
        "estimated": round(envelope["serialized_bytes"] / 4),
        "method": "bytes/4",
        "note": "estimate only; actual model tokens depend on the consuming model",
    }
    return envelope


def _envelope(units: list[dict], unit_slice_ids: list[list[str]],
              slice_store: dict, kept_units: set[int],
              kept_slices: set[str], omitted: list[dict], status: str) -> dict:
    kept_slice_ids = sorted(
        {slice_id for index in kept_units for slice_id in unit_slice_ids[index]}
        & kept_slices)
    return {
        "schema": "pl-03-context-budget-v1",
        "status": status,
        "units": [{"nav": units[index],
                   "slices": [slice_id for slice_id in unit_slice_ids[index]
                              if slice_id in kept_slices]}
                  for index in sorted(kept_units)],
        "slices": {slice_id: slice_store[slice_id] for slice_id in kept_slice_ids},
        "omitted_by_budget": omitted,
        "continuation": [],
    }
