"""IR V2 input assembler (Issue #87, stage: file-level fact transport).

This is the *only* module in the evidence-projection package that imports the
engine. It assembles the normalised IR V2 input record by reusing the graph's
own production entry points -- it never re-implements lock / thread / call
analysis and never modifies the engine:

    query_concurrency_context  -> thread_context + spawn_join + may_parallel
    query_access_lockset       -> held_locks + lock relations
    query_call_relation        -> may_call
    query_analysis(sparse_cfg) + build_deref_resolution -> deref_resolves_to /
                                                            same_storage

Contract honoured (Owner decision #87, R2):

* **reuse, don't re-implement** -- each fact class is read through its existing
  production entry point (``query_*`` / ``build_*``), with no re-derived points-to,
  lock, thread or call analysis and no engine mutation.
* **consistent snapshot** -- every query is issued against the *same* ``database``
  and ``file_path`` within one assembly; the caller supplies one ``run_context``
  that the transformer applies uniformly.
* **query-failed vs fact-absent** -- a non-``available`` analyzer status is
  recorded in ``missing[analyzer]`` (a *query failure*, surfaced as a limitation),
  whereas an ``available`` status with empty lists is a truthful *fact absence*
  and produces no limitation.
* **fail-closed** -- any unexpected exception from an engine entry point is
  captured as ``status="failed"`` + ``missing[analyzer]``, never re-raised.
* **existing FactBundle reuse** -- an optional already-built ``baseline_bundle``
  is passed through to the input record without rebuilding it or running a
  defect query; mismatch information already in the bundle (defect_type,
  request entry/target_symbols/effective workspace+database) and the current
  sparse_cfg event snapshot are checked fail-closed.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Iterable, Mapping

from provenlattice.analysis_call_relation import query_call_relation
from provenlattice.analysis_concurrency_context import (
    query_access_lockset,
    query_concurrency_context,
)
from provenlattice.analysis_query import query_analysis
from provenlattice.deref_resolution import build_deref_resolution


def _q(repo, database, file_path) -> tuple[str, Any, str | None]:
    """Run one read-only engine entry point and classify its outcome.

    Returns ``(status, payload, reason)`` where ``payload`` is the analyzer's
    output (or ``None`` on failure). Never raises.
    """
    try:
        result = query_concurrency_context(repo, file_path, database=database)
        status = str(result.get("status") or "failed")
        return status, result, result.get("reason")
    except Exception as exc:  # noqa: BLE001 -- fail-closed on any fault
        return "failed", None, "%s: %s" % (type(exc).__name__, exc)


def _ql(repo, database, file_path) -> tuple[str, Any, str | None]:
    try:
        result = query_access_lockset(repo, file_path, database=database)
        status = str(result.get("status") or "failed")
        return status, result, result.get("reason")
    except Exception as exc:  # noqa: BLE001
        return "failed", None, "%s: %s" % (type(exc).__name__, exc)


def _qc(repo, database, file_path) -> tuple[str, Any, str | None]:
    try:
        result = query_call_relation(repo, file_path, database=database)
        status = str(result.get("status") or "failed")
        return status, result, result.get("reason")
    except Exception as exc:  # noqa: BLE001
        return "failed", None, "%s: %s" % (type(exc).__name__, exc)


def _qd(repo, database, file_path, enable_deref):
    try:
        env = query_analysis(repo, "sparse_cfg", file_path=file_path,
                             database=database)
        if env.get("status") != "available":
            return (str(env.get("status") or "failed"), None,
                    env.get("reason"), None)
        events = env.get("events") or []
        result = build_deref_resolution(events, enable=enable_deref)
        # A real sparse_cfg envelope always carries "events" (possibly []).
        # It is the existing current-snapshot ledger used to verify a baseline
        # bundle without issuing any additional query.
        snapshot = list(events) if "events" in env else None
        return "available", result, None, snapshot
    except Exception as exc:  # noqa: BLE001
        return "failed", None, "%s: %s" % (type(exc).__name__, exc), None


def _aggregate(statuses: list[str]) -> str:
    if not statuses:
        return "failed"
    if all(s == "available" for s in statuses):
        return "available"
    if any(s == "available" for s in statuses):
        return "partial"
    for s in ("failed", "stale", "not_built", "unsupported", "timeout"):
        if s in statuses:
            return s
    return statuses[0]


def _normalized_path(value: Any) -> str | None:
    """Canonical comparison key for a repo/database path, never raised."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return os.path.normcase(os.path.realpath(os.path.abspath(text)))
    except (OSError, ValueError):
        return None


def _effective_database(repo: str | Path, database: str | Path | None):
    if database is not None and str(database).strip():
        return database
    try:
        return Path(repo) / ".provenlattice" / "codegraph.db"
    except (TypeError, ValueError):
        return None


def _baseline_origin_error(
    baseline: Mapping[str, Any],
    repo: str | Path,
    database: str | Path | None,
    defect_type: str,
    target_symbols: Any = (),
) -> str | None:
    """Fail-closed reuse check for an existing FactBundle.

    Only identity fields already published in the bundle are compared:
    ``defect_type``, ``request.entry`` / ``request.defect_type`` /
    ``request.target_symbols`` and the **effective** workspace/database paths
    (a default database path and its explicit spelling are equivalent in both
    directions).  No engine or database query is issued.
    """
    def symbols(value: Any) -> list[str]:
        if value is None or value == "":
            return []
        if isinstance(value, str):
            return [value]
        if isinstance(value, (list, tuple)):
            return [str(item) for item in value]
        return [str(value)]

    baseline_type = str(baseline.get("defect_type") or "")
    if baseline_type and defect_type and baseline_type != defect_type:
        return "baseline_defect_type_mismatch:%s!=%s" % (
            baseline_type, defect_type)
    request = baseline.get("request")
    if not isinstance(request, Mapping):
        return None
    request_type = str(request.get("defect_type") or "")
    if request_type and defect_type and request_type != defect_type:
        return "baseline_request_defect_type_mismatch:%s!=%s" % (
            request_type, defect_type)
    expected_entry = {
        "race_condition": "analyze_shared_access",
        "double_free": "analyze_double_free",
        "lock_order": "analyze_lock_order",
        "resource_lifetime": "analyze_resource_lifetime",
        "use_after_free": "analyze_use_after_free",
        "null_flow": "analyze_null_flow",
        "mismatched_free": "analyze_mismatched_free",
    }.get(defect_type)
    request_entry = str(request.get("entry") or "")
    if request_entry and expected_entry and request_entry != expected_entry:
        return "baseline_query_entry_mismatch:%s!=%s" % (
            request_entry, expected_entry)
    if "target_symbols" in request:
        if symbols(request.get("target_symbols")) != symbols(target_symbols):
            return "baseline_target_symbols_mismatch"
    expected_repo = _normalized_path(request.get("case_workdir"))
    actual_repo = _normalized_path(repo)
    if expected_repo and actual_repo and expected_repo != actual_repo:
        return "baseline_case_workdir_mismatch"
    request_database = request.get("database")
    if request_database is not None and str(request_database).strip():
        base_database = request_database
    else:
        base_root = (request.get("case_workdir")
                     or repo)
        base_database = _effective_database(base_root, None)
    actual_database = _effective_database(repo, database)
    expected_db_key = _normalized_path(base_database)
    actual_db_key = _normalized_path(actual_database)
    if expected_db_key and actual_db_key and expected_db_key != actual_db_key:
        return "baseline_database_mismatch"
    return None


_LOCKSET_ABSENT = object()
_LOCKSET_INVALID = object()


def _lockset_signature(value: Any):
    if value is None:
        return _LOCKSET_ABSENT
    if not isinstance(value, (list, tuple)):
        return _LOCKSET_INVALID
    if any(not isinstance(item, str) for item in value):
        return _LOCKSET_INVALID
    return tuple(sorted(set(value)))


def _format_lockset(signature: Any) -> str:
    if signature is _LOCKSET_ABSENT:
        return "<missing>"
    if signature is _LOCKSET_INVALID:
        return "<invalid>"
    return "[" + ",".join(signature) + "]"


def _baseline_lockset_error(
    baseline: Mapping[str, Any],
    lockset: Mapping[str, Any],
) -> str | None:
    """Verify a baseline's explicit held-lock sets against the current
    ``query_access_lockset`` result already fetched for this assembly.

    A missing lockset record / missing ``held_locks`` field is distinct from a
    known empty set ``[]``; comparison is order-independent set equality.
    """
    if not isinstance(lockset, Mapping):
        return "baseline_snapshot_lockset_unavailable:invalid"
    records = lockset.get("access_locksets")
    if not isinstance(records, list):
        return "baseline_snapshot_lockset_unavailable:invalid"
    current: dict[str, set] = {}
    for record in records:
        if not isinstance(record, Mapping):
            continue
        event_id = str(record.get("access_event_id") or "").strip()
        if not event_id:
            continue
        if "held_locks" not in record or record.get("held_locks") is None:
            signature = _LOCKSET_ABSENT
        else:
            signature = _lockset_signature(record.get("held_locks"))
        current.setdefault(event_id, set()).add(signature)

    def check_item(item: Mapping[str, Any],
                   event_id_value: Any = None,
                   source_id_value: Any = None) -> str | None:
        eid = str(event_id_value if event_id_value is not None
                  else item.get("event_id") or "").strip()
        sid = str(source_id_value if source_id_value is not None
                  else item.get("source_fact_id") or "").strip()
        event_ids: list[str] = []
        if eid:
            event_ids.append(eid)
        if sid and sid != eid and (sid.startswith("event:") or sid in current):
            event_ids.append(sid)
        if not event_ids:
            return None
        has_baseline_locks = ("held_locks" in item
                              and item.get("held_locks") is not None)
        baseline_sig = (_lockset_signature(item.get("held_locks"))
                        if has_baseline_locks else _LOCKSET_ABSENT)
        kind = str(item.get("access_type") or item.get("kind") or "").strip().upper()
        baseline_nonempty = isinstance(baseline_sig, tuple) and bool(baseline_sig)
        for event_id in event_ids:
            current_sigs = current.get(event_id)
            requires_check = (
                kind in ("READ", "WRITE")
                or baseline_nonempty
                or current_sigs is not None
            )
            if not requires_check:
                continue
            if baseline_sig is _LOCKSET_INVALID:
                return ("baseline_snapshot_lockset_malformed_in_baseline:%s"
                        % event_id)
            if baseline_sig is _LOCKSET_ABSENT:
                return ("baseline_snapshot_lockset_missing_in_baseline:%s"
                        % event_id)
            if not current_sigs:
                return "baseline_snapshot_lockset_missing:%s" % event_id
            if len(current_sigs) != 1:
                return "baseline_snapshot_lockset_ambiguous:%s" % event_id
            current_sig = next(iter(current_sigs))
            if current_sig is _LOCKSET_ABSENT:
                return "baseline_snapshot_lockset_missing:%s" % event_id
            if current_sig is _LOCKSET_INVALID:
                return "baseline_snapshot_lockset_malformed:%s" % event_id
            if baseline_sig != current_sig:
                return "baseline_snapshot_lockset_mismatch:%s:%s!=%s" % (
                    event_id, _format_lockset(baseline_sig),
                    _format_lockset(current_sig))
        return None

    bundle_entries = baseline.get("evidence_locations")
    if isinstance(bundle_entries, list):
        for pc in bundle_entries:
            if not isinstance(pc, Mapping):
                continue
            for field in ("access_rows", "release_sites"):
                children = pc.get(field)
                if not isinstance(children, list):
                    continue
                for item in children:
                    if isinstance(item, Mapping):
                        error = check_item(
                            item, item.get("event_id"),
                            item.get("source_fact_id"))
                        if error:
                            return error
    supporting = baseline.get("supporting_locations")
    if isinstance(supporting, list):
        for item in supporting:
            if isinstance(item, Mapping):
                error = check_item(
                    item, item.get("event_id"), item.get("source_fact_id"))
                if error:
                    return error
    return None


def _snapshot_identity_matches(identity: str, declaration: str) -> bool:
    if identity == declaration:
        return True
    # Non-race candidate identities may be scoped with ``symbol:<id>#<decl>``.
    return identity.endswith("#" + declaration)


def _path_key(value: Any) -> str:
    text = str(value or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return os.path.normcase(text)


def _baseline_snapshot_error(
    baseline: Mapping[str, Any],
    file_path: str,
    events: Iterable[Mapping[str, Any]],
) -> str | None:
    """Verify a baseline's cited engine events still belong to the current
    sparse_cfg snapshot of ``file_path``.

    The check consumes only the already-issued sparse_cfg query (event ids,
    file, line, annotations).  Anything that cannot be proven against this
    snapshot — different file, missing event, moved line, changed access
    subject/declaration/kind, or malformed identity containers — fails closed.
    """
    current: dict[str, Mapping[str, Any]] = {}
    for event in events:
        if isinstance(event, Mapping) and event.get("event_id"):
            current[str(event["event_id"])] = event
    target_file = _path_key(file_path)
    verified_events = 0
    bundle_entries = baseline.get("evidence_locations")
    has_candidates = isinstance(bundle_entries, list) and bool(bundle_entries)

    candidate_identities: dict[str, tuple[str, str]] = {}
    if isinstance(bundle_entries, list):
        for index, pc in enumerate(bundle_entries):
            if not isinstance(pc, Mapping):
                continue
            key = str(pc.get("candidate_key") or "").strip()
            if key and key not in candidate_identities:
                candidate_identities[key] = (
                    str(pc.get("identity") or "").strip(),
                    str(pc.get("subject") or "").strip())
            for field in ("access_rows", "release_sites"):
                children = pc.get(field)
                if children is not None and not isinstance(children, list):
                    return "baseline_candidate_%d_%s_not_list" % (index, field)

    def check_ref(file_value: Any, line_value: Any,
                  event_id: Any, source_fact_id: Any,
                  cand_identity: str = "", cand_subject: str = "",
                  kind_value: Any = "") -> str | None:
        nonlocal verified_events
        file_key = _path_key(file_value)
        if file_key and target_file and file_key != target_file:
            return "baseline_snapshot_file_unverifiable:%s" % file_key
        event_ids: list[str] = []
        eid = str(event_id or "").strip()
        sid = str(source_fact_id or "").strip()
        if eid:
            event_ids.append(eid)
        if sid and sid != eid and (sid.startswith("event:") or sid in current):
            event_ids.append(sid)
        for item in event_ids:
            event = current.get(item)
            if event is None:
                return "baseline_snapshot_event_missing:%s" % item
            event_file = _path_key(
                event.get("file") or event.get("relative_path"))
            if event_file and target_file and event_file != target_file:
                return "baseline_snapshot_file_unverifiable:%s" % event_file
            line = _as_int_line(line_value)
            event_line = _as_int_line(event.get("start_line"))
            if line > 0 and event_line > 0 and line != event_line:
                return "baseline_snapshot_line_mismatch:%s" % item
            annotations = event.get("annotations")
            if cand_identity or cand_subject:
                if not isinstance(annotations, Mapping):
                    return "baseline_snapshot_event_semantics_missing:%s" % item
                ann_decl = str(annotations.get("subject_decl") or "").strip()
                ann_subject = str(annotations.get("subject") or "").strip()
                if cand_identity:
                    if not ann_decl:
                        return ("baseline_snapshot_event_semantics_missing:%s"
                                % item)
                    if not _snapshot_identity_matches(cand_identity, ann_decl):
                        return "baseline_snapshot_subject_mismatch:%s!=%s" % (
                            cand_identity, ann_decl)
                if cand_subject:
                    if not ann_subject:
                        return ("baseline_snapshot_event_semantics_missing:%s"
                                % item)
                    if cand_subject != ann_subject:
                        return "baseline_snapshot_subject_mismatch:%s!=%s" % (
                            cand_subject, ann_subject)
            kind = str(kind_value or "").strip().upper()
            if kind:
                event_kind = str(event.get("event_type") or "").strip().upper()
                ann_kind = ""
                if isinstance(annotations, Mapping):
                    ann_kind = str(
                        annotations.get("access_kind") or "").strip().upper()
                if event_kind and kind != event_kind:
                    return "baseline_snapshot_access_kind_mismatch:%s!=%s" % (
                        kind, event_kind)
                if ann_kind and kind != ann_kind:
                    return "baseline_snapshot_access_kind_mismatch:%s!=%s" % (
                        kind, ann_kind)
            verified_events += 1
        return None

    if isinstance(bundle_entries, list):
        for pc in bundle_entries:
            if not isinstance(pc, Mapping):
                continue
            cand_identity = str(pc.get("identity") or "").strip()
            cand_subject = str(pc.get("subject") or "").strip()
            anchor = pc.get("primary_anchor")
            if isinstance(anchor, Mapping):
                error = check_ref(anchor.get("file"), anchor.get("line"),
                                  "", "")
                if error:
                    return error
            for row in pc.get("access_rows") or ():
                if isinstance(row, Mapping):
                    error = check_ref(
                        row.get("file"), row.get("line"),
                        row.get("event_id"), row.get("source_fact_id"),
                        cand_identity, cand_subject,
                        row.get("access_type") or row.get("kind"))
                    if error:
                        return error
            for site in pc.get("release_sites") or ():
                if isinstance(site, Mapping):
                    error = check_ref(
                        site.get("file"), site.get("line"),
                        site.get("event_id"), site.get("source_fact_id"),
                        cand_identity, cand_subject,
                        site.get("access_type") or site.get("kind"))
                    if error:
                        return error
    supporting = baseline.get("supporting_locations")
    if isinstance(supporting, list):
        for loc in supporting:
            if isinstance(loc, Mapping):
                ckey = str(loc.get("candidate_key") or "").strip()
                cand_identity, cand_subject = candidate_identities.get(
                    ckey, ("", ""))
                error = check_ref(
                    loc.get("file"), loc.get("line"),
                    loc.get("event_id"), loc.get("source_fact_id"),
                    cand_identity, cand_subject,
                    loc.get("access_type") or loc.get("kind"))
                if error:
                    return error
    if has_candidates and verified_events == 0:
        return "baseline_snapshot_unverifiable:no_cited_engine_event"
    return None


def _as_int_line(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def assemble_ir_v2_input(
    repo: str | Path,
    database: str | Path | None = None,
    *,
    file_path: str | None = None,
    enable_deref: bool = False,
    defect_type: str = "race_condition",
    baseline_bundle: Mapping[str, Any] | None = None,
    include_candidates: bool = False,
    target_symbols: Any = (),
) -> dict[str, Any]:
    """Assemble the IR V2 input record for one file.

    ``file_path`` is required (the five fact classes are file-scoped); a missing
    ``file_path`` yields a fail-closed ``failed`` record rather than a fabricate
    whole-repo answer.

    ``baseline_bundle`` (optional) is an already-built FactBundle v2.1.  It is
    passed through verbatim; this assembler never rebuilds one and never runs a
    defect query.  ``include_candidates`` explicitly requests candidate binding
    even when no bundle is available (a request that cannot be satisfied is
    reported as ``CANDIDATE_REQUESTED_BUT_UNAVAILABLE`` by ``ir_v2``).
    Information already inside the bundle (defect_type / query entry /
    target_symbols / effective workspace & database) and the current
    sparse_cfg event snapshot are checked for reuse mismatches without extra
    queries.
    """
    requested = bool(include_candidates or baseline_bundle is not None)
    unavailable_reason: str | None = None
    kept_baseline: Mapping[str, Any] | None = None
    if baseline_bundle is not None:
        if not isinstance(baseline_bundle, Mapping):
            unavailable_reason = "baseline_bundle_not_mapping"
        else:
            kept_baseline = baseline_bundle
            origin_error = _baseline_origin_error(
                baseline_bundle, repo, database, defect_type,
                target_symbols=target_symbols)
            if origin_error:
                unavailable_reason = origin_error
    if not file_path:
        record = {
            "defect_type": defect_type,
            "file_path": "",
            "status": "failed",
            "reason": "file_path is required for IR V2 file-level facts",
            "missing": {"file_path": "missing file_path"},
            "concurrency_context": None,
            "access_lockset": None,
            "call_relation": None,
            "deref_resolution": None,
            "baseline_bundle": kept_baseline,
            "enable_deref": enable_deref,
            "error": "invalid_request",
        }
        if requested:
            record["include_candidates"] = True
            record["baseline_unavailable_reason"] = (
                unavailable_reason or "file_path_required")
        return record

    cc_status, cc, cc_reason = _q(repo, database, file_path)
    lockset_status, lockset, lockset_reason = _ql(repo, database, file_path)
    callrel_status, callrel, callrel_reason = _qc(repo, database, file_path)
    deref_status, deref, deref_reason, sparse_snapshot = _qd(
        repo, database, file_path, enable_deref)

    if (kept_baseline is not None and unavailable_reason is None):
        if deref_status != "available":
            unavailable_reason = "baseline_snapshot_unavailable:%s" % deref_status
        elif lockset_status != "available":
            unavailable_reason = (
                "baseline_snapshot_lockset_unavailable:%s" % lockset_status)
        elif sparse_snapshot is None:
            unavailable_reason = "baseline_snapshot_unavailable:events_missing"
        else:
            snapshot_error = _baseline_snapshot_error(
                kept_baseline, file_path, sparse_snapshot)
            if snapshot_error:
                unavailable_reason = snapshot_error
            else:
                lockset_error = _baseline_lockset_error(
                    kept_baseline, lockset)
                if lockset_error:
                    unavailable_reason = lockset_error

    statuses = [cc_status, lockset_status, callrel_status, deref_status]
    missing: dict[str, str] = {}
    if cc_status != "available":
        missing["concurrency_context"] = str(cc_reason or cc_status)
    if lockset_status != "available":
        missing["access_lockset"] = str(lockset_reason or lockset_status)
    if callrel_status != "available":
        missing["call_relation"] = str(callrel_reason or callrel_status)
    if deref_status != "available":
        missing["deref_resolution"] = str(deref_reason or deref_status)

    record = {
        "defect_type": defect_type,
        "file_path": file_path,
        "status": _aggregate(statuses),
        "reason": None,
        "missing": missing,
        "concurrency_context": cc if cc_status == "available" else None,
        "access_lockset": lockset if lockset_status == "available" else None,
        "call_relation": callrel if callrel_status == "available" else None,
        "deref_resolution": deref if deref_status == "available" else None,
        "baseline_bundle": kept_baseline,
        "enable_deref": enable_deref,
        "error": None,
    }
    if requested:
        record["include_candidates"] = True
    if unavailable_reason:
        record["baseline_unavailable_reason"] = unavailable_reason
    return record


__all__ = ["assemble_ir_v2_input"]
