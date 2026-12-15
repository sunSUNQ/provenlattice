"""Canonical Evidence IR V2 (Issue #87).

A pure, deterministic transformer that projects the five *file-level*
concurrency fact classes (already produced by the graph, but never before
projected into the skill-facing evidence interface) into a typed, versioned IR.

    Engine analyzers (thread_context / access_lockset / call_relation /
    deref_resolution) -> IR V2 input record -> :func:`assemble_ir_v2`
    -> Canonical Evidence IR V2

Positioning (Owner decision #87): this is a **new IR V2**, parallel to the
frozen IR V1 (``ir.py``). It does NOT extend IR V1, does NOT modify the GATE-0
FactBundle v2.1, and does NOT re-implement any engine analysis -- it consumes
the already-serialised outputs of the engine's ``build_*`` / ``query_*`` entry
points (via the :mod:`.ir_v2_source` assembler, which is the *only* module that
imports the engine).

The central design distinction (see the #87 field-mapping matrix):

* **Facts** -- atomic, single-owner observations: ``thread_entry_point`` /
  ``thread_spawn`` / ``thread_join`` / ``resource_lifetime`` / ``may_parallel`` /
  ``held_locks`` (plus the candidate-bound ``shared_access`` baseline when a
  FactBundle v2.1 is supplied).
* **Relations** -- typed connections between facts/entities: ``spawn_join`` /
  ``protect`` / ``same_lock`` / ``different_lock`` / ``unlock_omitted_on_path`` /
  ``may_call`` / ``deref_resolves_to`` / ``same_storage``.

Semantic limits enforced (and validated) here:

* ``held_locks`` is a **fact** (a per-access must-hold lock set, always
  ``ambiguous``); the lock *protecting* an access is the ``protect`` relation.
  Neither is promoted to ``GUARDED_BY``.
* ``spawn_join`` is a pairing/coordination relation, never ``HAPPENS_BEFORE``.
* ``may_parallel`` confidence is ``ambiguous`` / ``unresolved`` only (never a
  resolved concurrency verdict).
* ``deref_resolves_to`` preserves the three-state ``must`` / ``may`` / ``unknown``
  and never upgrades ``may`` to ``must``.
* ``may_call`` preserves the frozen fail-closed rule: a target is named only for
  ``unique_same_file_assignment``; zero and two-or-more both answer ``[]``.
* ``candidate_id`` is nullable: file-level facts/relations exist before any
  candidate is identified and are NOT evidence of an invalid fact.

This module imports only ``.ir`` (for the shared status enums) and the standard
library. It never imports the engine, GT, Prompt, Skill or Scorer, and it never
mutates its inputs.
"""

from __future__ import annotations

import copy
import json
from typing import Any, Mapping

from . import ir

IR_SCHEMA_VERSION = "2"
PROJECTOR_VERSION = "2"

# The IR V2 contract marker and the input-record schema version. The input
# record is the normalised, engine-agnostic payload assembled by
# ``ir_v2_source.assemble_ir_v2_input`` (or synthesised by tests).
CONTRACT_VERSION = "canonical-evidence-ir-v2"
INPUT_SCHEMA_VERSION = "ir-v2-input-v1"

# Reuse the frozen status enums so IR V2 and IR V1 never drift on the meaning of
# a terminal status or claim status.
BUNDLE_STATUSES = ir.BUNDLE_STATUSES
CLAIM_STATUSES = ir.CLAIM_STATUSES
NOT_RECORDED = ir.NOT_RECORDED

# The ten standard blocks, identical skeleton to IR V1 so a consumer can
# navigate both versions the same way.
IR_BLOCKS = (
    "run", "candidates", "claims", "facts", "relations",
    "locations", "provenance", "coverage", "limitations", "source_envelope",
)

# --- typed fact / relation vocabularies -------------------------------------

FACT_TYPES = (
    "shared_access",
    "thread_entry_point",
    "thread_spawn",
    "thread_join",
    "resource_lifetime",
    "may_parallel",
    "held_locks",
)

RELATION_TYPES = (
    "spawn_join",
    "protect",
    "same_lock",
    "different_lock",
    "unlock_omitted_on_path",
    "may_call",
    "deref_resolves_to",
    "same_storage",
)

# Confidence is type-specific and is the *only* place a verdict level is
# expressed. The per-type vocabularies below encode the semantic limits the
# Owner froze: may_parallel / held_locks can never be ``definite``;
# deref_resolves_to keeps the three-state; may_call keeps the fail-closed
# resolution vocabulary.
FACT_CONFIDENCE_BY_TYPE: dict[str, tuple[str, ...]] = {
    "shared_access": ("definite",),
    "thread_entry_point": ("definite",),
    "thread_spawn": ("definite",),
    "thread_join": ("definite",),
    "resource_lifetime": ("candidate",),
    "may_parallel": ("ambiguous", "unresolved"),
    "held_locks": ("ambiguous",),
}

RELATION_CONFIDENCE_BY_TYPE: dict[str, tuple[str, ...]] = {
    "spawn_join": ("definite",),
    "protect": ("ambiguous",),
    "same_lock": ("ambiguous",),
    "different_lock": ("ambiguous",),
    "unlock_omitted_on_path": ("ambiguous",),
    "may_call": ("unknown", "unique_same_file_assignment",
                 "ambiguous_multiple_assignments"),
    "deref_resolves_to": ("must", "may", "unknown"),
    "same_storage": ("must",),
}

# First-order relations the graph does NOT produce. They are listed explicitly
# in ``coverage.not_produced`` (never emitted as relations, never implied).
NOT_PRODUCED = ("happens_before", "guarded_by")

# Candidate-binding modes (reported in coverage.candidate_binding.mode).
CANDIDATE_BINDING_FILE_LEVEL_ONLY = "FILE_LEVEL_ONLY"
CANDIDATE_BINDING_CANDIDATE_BOUND = "CANDIDATE_BOUND"
CANDIDATE_BINDING_REQUESTED_BUT_UNAVAILABLE = (
    "CANDIDATE_REQUESTED_BUT_UNAVAILABLE")
CANDIDATE_BINDING_MODES = (
    CANDIDATE_BINDING_FILE_LEVEL_ONLY,
    CANDIDATE_BINDING_CANDIDATE_BOUND,
    CANDIDATE_BINDING_REQUESTED_BUT_UNAVAILABLE,
)
# FactBundle v2.1 terminal statuses that cannot authorise candidate binding.
# A missing status is tolerated for older synthetic bundles; ``ok``/``partial``
# and the valid empty bundle keep their evidence semantics.
_BASELINE_USABLE_STATUSES = frozenset({"", "ok", "partial", "empty"})

# Mapping from an input-record terminal status to the IR bundle_status.
_STATUS_TO_BUNDLE = {
    "available": "ok",
    "ok": "ok",
    "empty": "empty",
    "partial": "partial",
    "stale": "stale",
    "not_built": "not_built",
    "unsupported": "unsupported_only",
    "failed": "failed",
    "timeout": "timeout",
}


# ---------------------------------------------------------------------------
# small pure helpers
# ---------------------------------------------------------------------------


def _rc(ctx: Mapping[str, Any], name: str) -> str:
    value = ctx.get(name)
    if value is None or str(value) == "":
        return NOT_RECORDED
    return value if isinstance(value, str) else str(value)


def _pstr(value: Any) -> str:
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _span(value: Any) -> list[int]:
    if isinstance(value, (list, tuple)) and len(value) >= 2:
        try:
            return [int(value[0] or 0), int(value[1] or 0)]
        except (TypeError, ValueError):
            return [0, 0]
    return [0, 0]


def _first(record: Mapping[str, Any], *keys: str) -> str:
    for key in keys:
        value = record.get(key)
        if value is not None and str(value) != "":
            return str(value)
    return ""


def _line(record: Mapping[str, Any]) -> int:
    for key in ("start_line", "line"):
        value = record.get(key)
        if value is not None:
            return _as_int(value)
    return 0


# ---------------------------------------------------------------------------
# fact / relation builders (one per type, engine field -> typed payload)
# ---------------------------------------------------------------------------


def _fact(fact_type, fact_id, payload, *, confidence, candidate_id=None,
          file="", line=0, line_span=None, provenance="") -> dict[str, Any]:
    return {
        "fact_id": _pstr(fact_id),
        "fact_type": fact_type,
        "candidate_id": candidate_id,
        "file": _pstr(file),
        "line": line,
        "line_span": line_span if line_span is not None else [line, line],
        "provenance": _pstr(provenance),
        "confidence": confidence,
        "payload": payload,
    }


def _relation(relation_type, relation_id, endpoints, payload, *,
              confidence, candidate_id=None,
              provenance="") -> dict[str, Any]:
    return {
        "relation_id": _pstr(relation_id),
        "relation_type": relation_type,
        "candidate_id": candidate_id,
        "confidence": confidence,
        "endpoints": list(endpoints),
        "payload": payload,
        "provenance": _pstr(provenance),
    }


def _thread_entry_facts(record: Mapping[str, Any], file: str) -> list[dict]:
    out = []
    for name in sorted(record.get("thread_entry_points") or []):
        out.append(_fact(
            "thread_entry_point", "entry:" + _pstr(name),
            {"function": _pstr(name)},
            confidence="definite", file=file,
            provenance="analysis_concurrency_context.build_concurrency_context",
        ))
    return out


def _thread_spawn_facts(record: Mapping[str, Any], file: str) -> list[dict]:
    # Event-level facts carry byte offsets (``start_byte``/``end_byte``), not
    # source lines; ``line`` stays 0 (never fabricate a line from a byte offset).
    out = []
    for event in record.get("spawns") or []:
        if not isinstance(event, Mapping):
            continue
        payload = copy.deepcopy(dict(event))
        out.append(_fact(
            "thread_spawn", _first(event, "event_id"), payload,
            confidence="definite", file=file,
            provenance="analysis_concurrency_context.build_concurrency_context",
        ))
    return out


def _thread_join_facts(record: Mapping[str, Any], file: str) -> list[dict]:
    out = []
    for event in record.get("joins") or []:
        if not isinstance(event, Mapping):
            continue
        payload = copy.deepcopy(dict(event))
        out.append(_fact(
            "thread_join", _first(event, "event_id"), payload,
            confidence="definite", file=file,
            provenance="analysis_concurrency_context.build_concurrency_context",
        ))
    return out


def _resource_lifetime_facts(record: Mapping[str, Any], file: str) -> list[dict]:
    out = []
    for item in record.get("resource_lifetime") or []:
        if not isinstance(item, Mapping):
            continue
        payload = copy.deepcopy(dict(item))
        out.append(_fact(
            "resource_lifetime", _first(item, "spawn_event_id", "object"), payload,
            confidence="candidate", file=file,
            provenance="analysis_concurrency_context.build_concurrency_context",
        ))
    return out


def _may_parallel_facts(record: Mapping[str, Any], file: str) -> list[dict]:
    out = []
    for item in record.get("may_parallel") or []:
        if not isinstance(item, Mapping):
            continue
        confidence = _pstr(item.get("candidate_state")) or "ambiguous"
        if confidence not in FACT_CONFIDENCE_BY_TYPE["may_parallel"]:
            confidence = "ambiguous"  # fail-closed: never upgrade to definite
        identity = _pstr(item.get("identity"))
        subject = _pstr(item.get("subject"))
        fact_id = "may_parallel:" + (identity or ("unresolved:" + subject))
        payload = copy.deepcopy(dict(item))
        out.append(_fact(
            "may_parallel", fact_id, payload,
            confidence=confidence, file=file,
            provenance="analysis_concurrency_context.build_concurrency_context",
        ))
    return out


def _held_locks_facts(record: Mapping[str, Any], file: str) -> list[dict]:
    # access_locksets carry real source lines (``start_line``/``end_line``).
    out = []
    for item in record.get("access_locksets") or []:
        if not isinstance(item, Mapping):
            continue
        start_line = _as_int(item.get("start_line"))
        end_line = _as_int(item.get("end_line")) or start_line
        payload = copy.deepcopy(dict(item))
        out.append(_fact(
            "held_locks", _first(item, "access_event_id"), payload,
            confidence="ambiguous", file=file, line=start_line,
            line_span=[start_line, end_line],
            provenance="concurrency_lock_scenarios.build_access_lockset",
        ))
    return out


def _spawn_join_relations(record: Mapping[str, Any]) -> list[dict]:
    out = []
    for item in record.get("spawn_join_pairs") or []:
        if not isinstance(item, Mapping):
            continue
        spawn = _pstr(item.get("spawn"))
        join = _pstr(item.get("join"))
        payload = {
            "owner": _pstr(item.get("owner")),
            "handle_decl": _pstr(item.get("handle_decl")),
            "thread_function": _pstr(item.get("thread_function")),
        }
        out.append(_relation(
            "spawn_join", "spawn_join:%s:%s" % (spawn, join), [spawn, join],
            payload, confidence="definite",
            provenance="analysis_concurrency_context.build_concurrency_context",
        ))
    return out


def _lockset_relations(record: Mapping[str, Any]) -> list[dict]:
    """Map access_lockset ``relations`` (PROTECTS / SAME_LOCK / DIFFERENT_LOCK /
    UNLOCK_OMITTED_ON_PATH) to typed IR V2 relations."""
    out = []
    kind_map = {
        "PROTECTS": "protect",
        "SAME_LOCK": "same_lock",
        "DIFFERENT_LOCK": "different_lock",
        "UNLOCK_OMITTED_ON_PATH": "unlock_omitted_on_path",
    }
    for item in record.get("relations") or []:
        if not isinstance(item, Mapping):
            continue
        kind = _pstr(item.get("relation"))
        relation_type = kind_map.get(kind)
        if relation_type is None:
            continue
        payload = copy.deepcopy(dict(item))
        payload.pop("relation", None)

        if relation_type in ("protect", "unlock_omitted_on_path"):
            lock = _pstr(item.get("lock"))
            access = _pstr(item.get("access_event_id"))
            relation_id = "%s:%s:%s" % (relation_type, lock, access)
            endpoints = [lock, access]
        else:  # same_lock / different_lock
            subject = _pstr(item.get("subject"))
            pair = [str(x) for x in (item.get("access_event_ids") or [])]
            relation_id = "%s:%s:%s" % (
                relation_type, subject, ":".join(pair))
            endpoints = pair
        out.append(_relation(
            relation_type, relation_id, endpoints, payload,
            confidence="ambiguous",
            provenance="concurrency_lock_scenarios.build_access_lockset",
        ))
    return out


def _may_call_relations(record: Mapping[str, Any]) -> list[dict]:
    out = []
    for item in record.get("call_relations") or []:
        if not isinstance(item, Mapping):
            continue
        decl = _pstr(item.get("subject_decl"))
        member = _pstr(item.get("subject_member"))
        resolution = _pstr(item.get("resolution")) or "unknown"
        payload = copy.deepcopy(dict(item))
        slot = "%s.%s" % (decl, member) if decl else member
        may_call = item.get("may_call") or []
        # Frozen fail-closed rule: zero / two-or-more targets both answer [].
        target = str(may_call[0]) if may_call else ""
        out.append(_relation(
            "may_call", "may_call:%s:%s" % (decl, member), [slot, target],
            payload, confidence=resolution,
            provenance="analysis_call_relation.build_call_relation",
        ))
    return out


def _deref_relations(record: Mapping[str, Any]) -> list[dict]:
    out = []
    for item in record.get("deref_resolves_to") or []:
        if not isinstance(item, Mapping):
            continue
        confidence = _pstr(item.get("confidence")) or "unknown"
        if confidence not in RELATION_CONFIDENCE_BY_TYPE["deref_resolves_to"]:
            confidence = "unknown"  # fail-closed: never upgrade to must
        access = _pstr(item.get("access_event_id"))
        target = _pstr(item.get("deref_resolves_to"))
        payload = copy.deepcopy(dict(item))
        out.append(_relation(
            "deref_resolves_to", "deref:%s" % access, [access, target], payload,
            confidence=confidence,
            provenance="deref_resolution.build_deref_resolution",
        ))
    return out


def _same_storage_relations(record: Mapping[str, Any]) -> list[dict]:
    out = []
    for item in record.get("same_storage") or []:
        if not isinstance(item, Mapping):
            continue
        storage = _pstr(item.get("storage_object_id"))
        payload = copy.deepcopy(dict(item))
        accesses = [
            _first(side, "access_event_id")
            for side in (item.get("accesses") or [])
            if isinstance(side, Mapping)
        ]
        out.append(_relation(
            "same_storage", "same_storage:%s" % storage, accesses, payload,
            confidence="must",
            provenance="deref_resolution.build_deref_resolution",
        ))
    return out


# ---------------------------------------------------------------------------
# baseline (FactBundle v2.1 -> candidate-bound facts / candidates / locations)
# ---------------------------------------------------------------------------


def _empty_binding_info(mode: str, *, baseline_status: str | None = None,
                        reason: str | None = None) -> dict[str, Any]:
    return {
        "mode": mode,
        "available": False,
        "reason": reason,
        "baseline_status": baseline_status,
        "candidate_ids": set(),
        "unique_event_owner": {},
        "candidates": [],
        "locations": [],
        "facts": [],
        "limitations": [],
        "source_location": None,
        "has_source_location": False,
    }


def _unavailable_binding_info(reason: str, *, baseline_status: str | None = None,
                              limitations: list[str] | None = None) -> dict[str, Any]:
    info = _empty_binding_info(
        CANDIDATE_BINDING_REQUESTED_BUT_UNAVAILABLE,
        baseline_status=baseline_status, reason=reason)
    info["limitations"] = list(limitations or ())
    return info


def _baseline_candidate_entry(bundle: Mapping[str, Any],
                              pc: Mapping[str, Any]) -> dict[str, Any]:
    ckey = _pstr(pc.get("candidate_key"))
    return {
        "id": ckey,
        "candidate_key": ckey,
        "defect_type": _pstr(bundle.get("defect_type")),
        "evidence_id": _pstr(pc.get("evidence_id")),
        "defect_key": _pstr(pc.get("defect_key")),
        "discriminator": _pstr(pc.get("discriminator")),
        "identity": _pstr(pc.get("identity")),
        "subject": _pstr(pc.get("subject")),
        "primary_anchor": copy.deepcopy(pc.get("primary_anchor")),
    }


def _baseline_location_entry(loc: Mapping[str, Any]) -> dict[str, Any]:
    # Every field is copied verbatim from the FactBundle projection: a
    # supporting location is never promoted to primary and an unresolved
    # anchor keeps its unresolved class / empty location.
    return {
        "candidate_id": _pstr(loc.get("candidate_key")),
        "file": _pstr(loc.get("file")),
        "line": _line(loc),
        "line_span": _span(loc.get("line_span")),
        "owner": _pstr(loc.get("owner")),
        "role": _pstr(loc.get("role")),
        "semantic_role": _pstr(loc.get("semantic_role")),
        "anchor_class": _pstr(loc.get("anchor_class")),
        "source_fact_id": _pstr(loc.get("source_fact_id")),
        "event_id": _pstr(loc.get("event_id")),
        "provenance": _pstr(loc.get("provenance")),
    }


def _baseline_binding_info(record: Mapping[str, Any]) -> dict[str, Any]:
    """Validate an existing FactBundle and project its candidate-bound data.

    Fail-closed: a missing/unusable baseline, an unusable bundle status,
    malformed candidate identity (empty/duplicate candidate_key) or malformed
    identity containers produce ``CANDIDATE_REQUESTED_BUT_UNAVAILABLE`` and
    never fabricate candidates/locations/facts.  Individual unresolved
    locations and missing access-row event ids are preserved honestly
    (unresolved stays unresolved; a row without a real fact id is skipped with
    a limitation).
    """
    baseline = record.get("baseline_bundle")
    requested = bool(
        record.get("include_candidates")
        or record.get("candidate_binding_requested")
        or isinstance(baseline, Mapping)
        or _pstr(record.get("baseline_unavailable_reason"))
    )
    if not requested:
        return _empty_binding_info(CANDIDATE_BINDING_FILE_LEVEL_ONLY)
    if not isinstance(baseline, Mapping):
        return _unavailable_binding_info(
            _pstr(record.get("baseline_unavailable_reason"))
            or "baseline_bundle_not_provided")
    pre_reason = _pstr(record.get("baseline_unavailable_reason"))
    if pre_reason:
        return _unavailable_binding_info(pre_reason)
    status = _pstr(baseline.get("status")).strip()
    if status not in _BASELINE_USABLE_STATUSES:
        return _unavailable_binding_info(
            "baseline_status=%s" % (status or "missing"),
            baseline_status=status or None)
    bundle_defect = _pstr(baseline.get("defect_type"))
    record_defect = _pstr(record.get("defect_type"))
    if bundle_defect and record_defect and bundle_defect != record_defect:
        return _unavailable_binding_info(
            "baseline_defect_type_mismatch:%s!=%s"
            % (bundle_defect, record_defect),
            baseline_status=status or None)
    evidence_locations = baseline.get("evidence_locations")
    if not isinstance(evidence_locations, list):
        return _unavailable_binding_info(
            "baseline_evidence_locations_missing",
            baseline_status=status or None)
    supporting_locations = baseline.get("supporting_locations")
    if not isinstance(supporting_locations, list):
        return _unavailable_binding_info(
            "baseline_supporting_locations_missing",
            baseline_status=status or None)

    limitations: list[str] = []
    candidates: list[dict[str, Any]] = []
    candidate_entries: list[Mapping[str, Any]] = []
    candidate_ids: set[str] = set()
    for index, pc in enumerate(evidence_locations):
        if not isinstance(pc, Mapping):
            return _unavailable_binding_info(
                "baseline_candidate_%d_not_mapping" % index,
                baseline_status=status or None)
        raw_key = pc.get("candidate_key")
        if not isinstance(raw_key, str) or not raw_key.strip():
            return _unavailable_binding_info(
                "baseline_candidate_%d_missing_candidate_key" % index,
                baseline_status=status or None)
        if raw_key in candidate_ids:
            return _unavailable_binding_info(
                "baseline_duplicate_candidate_key:%s" % raw_key,
                baseline_status=status or None)
        for field in ("access_rows", "release_sites"):
            children = pc.get(field)
            if children is not None and not isinstance(children, list):
                return _unavailable_binding_info(
                    "baseline_candidate_%d_%s_not_list" % (index, field),
                    baseline_status=status or None)
        candidate_ids.add(raw_key)
        candidate_entries.append(pc)
        candidates.append(_baseline_candidate_entry(baseline, pc))
    candidates.sort(key=lambda c: c["id"])

    # Explicit child identity must agree with its owning candidate before any
    # location/fact/event ownership is registered or projected.
    for pc in candidate_entries:
        ckey = _pstr(pc.get("candidate_key"))
        for field, label in (("access_rows", "access_row"),
                             ("release_sites", "release_site")):
            children = pc.get(field)
            if not isinstance(children, list):
                continue
            for child in children:
                if not isinstance(child, Mapping) or "candidate_key" not in child:
                    continue
                child_key = _pstr(child.get("candidate_key"))
                if child_key != ckey:
                    return _unavailable_binding_info(
                        "baseline_%s_candidate_key_conflict:%s!=%s"
                        % (label, ckey, child_key),
                        baseline_status=status or None)

    event_owners: dict[str, set[str]] = {}
    locations: list[dict[str, Any]] = []
    for index, loc in enumerate(supporting_locations):
        if not isinstance(loc, Mapping):
            limitations.append(
                "baseline supporting location %d is not a mapping; skipped"
                % index)
            continue
        ckey = _pstr(loc.get("candidate_key"))
        if not ckey or ckey not in candidate_ids:
            limitations.append(
                "baseline supporting location %d candidate_key unbound; skipped"
                % index)
            continue
        locations.append(_baseline_location_entry(loc))
        semantic_role = _pstr(loc.get("semantic_role"))
        anchor_class = _pstr(loc.get("anchor_class"))
        if (semantic_role != "candidate_anchor"
                and anchor_class != "unresolved"
                and not _pstr(loc.get("event_id"))
                and not _pstr(loc.get("source_fact_id"))):
            limitations.append(
                "baseline supporting location %d lacks event_id/source_fact_id; "
                "preserved without fabricated identity" % index)
        for field in ("event_id", "source_fact_id"):
            event_id = _pstr(loc.get(field))
            if event_id:
                event_owners.setdefault(event_id, set()).add(ckey)
    locations.sort(key=lambda l: (l["candidate_id"], l["file"], l["line"],
                                  l["semantic_role"], l["event_id"]))

    facts: list[dict[str, Any]] = []
    for pc in candidate_entries:
        ckey = _pstr(pc.get("candidate_key"))
        rows = pc.get("access_rows")
        if rows is None:
            rows = []
        if not isinstance(rows, list):
            limitations.append(
                "baseline candidate %s access_rows is not a list; skipped"
                % ckey)
            rows = []
        for index, row in enumerate(rows):
            if not isinstance(row, Mapping):
                limitations.append(
                    "baseline candidate %s access row %d is not a mapping; skipped"
                    % (ckey, index))
                continue
            fact_id = _first(row, "source_fact_id", "event_id")
            if not fact_id:
                limitations.append(
                    "baseline candidate %s access row %d lacks "
                    "source_fact_id/event_id; fact not projected"
                    % (ckey, index))
                continue
            facts.append(_fact(
                "shared_access",
                fact_id,
                copy.deepcopy(dict(row)),
                confidence="definite", candidate_id=ckey,
                file=_pstr(row.get("file")), line=_line(row),
                line_span=_span(row.get("line_span")),
                provenance=_pstr(row.get("provenance")),
            ))
            for field in ("event_id", "source_fact_id"):
                event_id = _pstr(row.get(field))
                if event_id:
                    event_owners.setdefault(event_id, set()).add(ckey)

    unique_owner = {
        event_id: next(iter(owners))
        for event_id, owners in event_owners.items()
        if len(owners) == 1
    }
    return {
        "mode": CANDIDATE_BINDING_CANDIDATE_BOUND,
        "available": True,
        "reason": None,
        "baseline_status": status or None,
        "candidate_ids": candidate_ids,
        "unique_event_owner": unique_owner,
        "candidates": candidates,
        "locations": locations,
        "facts": facts,
        "limitations": limitations,
        "source_location": copy.deepcopy(baseline.get("location_coverage")),
        "has_source_location": True,
    }


def _fact_identity_sort_key(fact: Mapping[str, Any]) -> tuple:
    candidate = _pstr(fact.get("candidate_id"))
    payload = fact.get("payload")
    try:
        payload_key = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                                 ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        payload_key = repr(payload)
    return (
        0 if fact.get("fact_type") == "shared_access" else 1,
        _pstr(fact.get("fact_type")),
        candidate,
        _pstr(fact.get("file")),
        int(fact.get("line") or 0),
        list(fact.get("line_span") or ()),
        payload_key,
        _pstr(fact.get("provenance")),
    )


def _ensure_unique_fact_ids(facts: list[dict[str, Any]]) -> None:
    """Make projected fact ids deterministic and globally unique.

    Source identity stays untouched inside every payload (``source_fact_id`` /
    ``event_id`` / ``access_event_id`` / ...); only the projection-level
    ``fact_id`` of colliding facts is disambiguated.  A ``shared_access`` fact
    keeps the preferred id when present; remaining colliding facts receive a
    stable ``<preferred>~<fact_type>[@<candidate_id>]`` suffix (with a numeric
    ``#N`` tail only if that name is already taken).  No fact is dropped.
    """
    groups: dict[str, list[dict[str, Any]]] = {}
    for fact in facts:
        groups.setdefault(_pstr(fact.get("fact_id")), []).append(fact)
    reserved = set(groups)
    for preferred in sorted(groups):
        group = groups[preferred]
        if len(group) == 1:
            continue
        group.sort(key=_fact_identity_sort_key)
        for fact in group[1:]:
            base = "%s~%s" % (preferred, _pstr(fact.get("fact_type")))
            candidate = _pstr(fact.get("candidate_id"))
            if candidate:
                base = "%s@%s" % (base, candidate)
            name = base
            tail = 2
            while name in reserved:
                name = "%s#%d" % (base, tail)
                tail += 1
            fact["fact_id"] = name
            reserved.add(name)


def _fact_event_ids(fact: Mapping[str, Any]) -> list[str]:
    payload = fact.get("payload") if isinstance(fact.get("payload"), Mapping) else {}
    fact_type = fact.get("fact_type")
    ids: list[Any] = []
    if fact_type == "held_locks":
        ids.append(payload.get("access_event_id") or fact.get("fact_id"))
    elif fact_type in ("thread_spawn", "thread_join"):
        ids.append(payload.get("event_id") or fact.get("fact_id"))
    elif fact_type == "resource_lifetime":
        ids.append(payload.get("spawn_event_id"))
    elif fact_type == "may_parallel":
        refs = payload.get("evidence_references")
        if isinstance(refs, (list, tuple)):
            ids.extend(refs)
        accesses = payload.get("accesses")
        if isinstance(accesses, list):
            for side in accesses:
                if isinstance(side, Mapping):
                    ids.append(side.get("event_id"))
    return [str(value) for value in ids if value not in (None, "")]


def _relation_event_ids(relation: Mapping[str, Any]) -> list[str]:
    payload = relation.get("payload") if isinstance(relation.get("payload"), Mapping) else {}
    relation_type = relation.get("relation_type")
    ids: list[Any] = []
    if relation_type in ("protect", "unlock_omitted_on_path",
                         "deref_resolves_to"):
        ids.append(payload.get("access_event_id"))
    elif relation_type in ("same_lock", "different_lock"):
        pairs = payload.get("access_event_ids")
        if isinstance(pairs, (list, tuple)):
            ids.extend(pairs)
    elif relation_type == "spawn_join":
        endpoints = relation.get("endpoints")
        if isinstance(endpoints, (list, tuple)):
            ids.extend(endpoints)
    elif relation_type == "same_storage":
        accesses = payload.get("accesses")
        if isinstance(accesses, list):
            for side in accesses:
                if isinstance(side, Mapping):
                    ids.append(side.get("access_event_id"))
        if not ids:
            endpoints = relation.get("endpoints")
            if isinstance(endpoints, (list, tuple)):
                ids.extend(endpoints)
    elif relation_type == "may_call":
        for field in ("read_event_ids", "write_event_ids"):
            values = payload.get(field)
            if isinstance(values, (list, tuple)):
                ids.extend(values)
    return [str(value) for value in ids if value not in (None, "")]


def _bind_explicit_identity(
    items: list[dict[str, Any]],
    unique_event_owner: Mapping[str, str],
    *,
    event_ids_of,
) -> None:
    """Bind only items whose every explicit event id has one unique owner.

    No filename, symbol-name, subject or text similarity is used.  An item
    whose ids are absent, unknown or owned by more than one candidate stays
    file-level (``candidate_id = None``).
    """
    if not unique_event_owner:
        return
    for item in items:
        if item.get("candidate_id") is not None:
            continue
        event_ids = event_ids_of(item)
        if not event_ids:
            continue
        owners: set[str] = set()
        for event_id in event_ids:
            owner = unique_event_owner.get(event_id)
            if owner is None:
                owners = set()
                break
            owners.add(owner)
        if len(owners) == 1:
            item["candidate_id"] = next(iter(owners))


# ---------------------------------------------------------------------------
# limitations
# ---------------------------------------------------------------------------


def _limitations(input_record: Mapping[str, Any], facts: list[dict],
                 binding_info: Mapping[str, Any] | None = None) -> list[str]:
    out: list[str] = []

    status = _pstr(input_record.get("status"))
    if status and status not in ("available", "ok"):
        out.append(
            "bundle status=%s: file-level evidence query did not deliver a "
            "complete available result" % status)

    missing = input_record.get("missing")
    if isinstance(missing, Mapping):
        for analyzer in sorted(missing):
            out.append("analyzer %s unavailable: %s"
                       % (analyzer, _pstr(missing.get(analyzer))))

    # The graph's own declared gaps live inside the concurrency_context bundle.
    cc = input_record.get("concurrency_context") or {}
    if isinstance(cc, Mapping):
        for gap in (cc.get("capability_gaps") or []):
            out.append("capability gap: " + _pstr(gap))
        for evidence in (cc.get("missing_evidence") or []):
            out.append("missing evidence: " + _pstr(evidence))

    if binding_info is not None:
        if binding_info.get("mode") == CANDIDATE_BINDING_REQUESTED_BUT_UNAVAILABLE:
            out.append(
                "%s: %s"
                % (CANDIDATE_BINDING_REQUESTED_BUT_UNAVAILABLE,
                   _pstr(binding_info.get("reason")) or "baseline unavailable"))
        for limitation in binding_info.get("limitations") or ():
            out.append(_pstr(limitation))

    # Per-fact degradations, mirroring IR V1's explicit-degradation rule.
    for f in facts:
        if not f["fact_id"]:
            out.append("fact of type %s lacks an engine fact id" % f["fact_type"])

    # Per-access held_locks limitations live inside the access_lockset bundle.
    lockset = input_record.get("access_lockset") or {}
    if isinstance(lockset, Mapping):
        for item in (lockset.get("access_locksets") or []):
            if isinstance(item, Mapping):
                for lim in (item.get("limitation") or []):
                    out.append("held_locks limitation: " + _pstr(lim))

    seen: set[str] = set()
    result: list[str] = []
    for item in out:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


# ---------------------------------------------------------------------------
# transformer
# ---------------------------------------------------------------------------


def assemble_ir_v2(
    input_record: Mapping[str, Any],
    *,
    run_context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Project an IR V2 input record into the Canonical Evidence IR V2.

    Pure and deterministic: never mutates ``input_record``, never reads the
    engine / DB / git HEAD, and returns an equal result for equal inputs.

    ``input_record`` is the normalised payload assembled by
    ``ir_v2_source.assemble_ir_v2_input`` (or synthesised by tests)::

        {
            "defect_type": str,
            "file_path": str,
            "status": "available" | "stale" | ...,
            "reason": None,
            "missing": {analyzer: reason},     # non-available analyzers
            "concurrency_context": {...} | None,
            "access_lockset": {...} | None,
            "call_relation": {...} | None,
            "deref_resolution": {...} | None,
            "baseline_bundle": {...} | None,   # optional FactBundle v2.1
        }
    """
    if not isinstance(input_record, Mapping):
        raise TypeError("input_record must be a mapping, got %r"
                        % (type(input_record).__name__,))

    record = dict(input_record)
    ctx = run_context if isinstance(run_context, Mapping) else {}
    file = _pstr(record.get("file_path"))
    defect_type = _pstr(record.get("defect_type"))

    cc = record.get("concurrency_context") or {}
    lockset = record.get("access_lockset") or {}
    callrel = record.get("call_relation") or {}
    deref = record.get("deref_resolution") or {}
    binding_info = _baseline_binding_info(record)
    baseline = record.get("baseline_bundle")
    usable_baseline = binding_info["available"] and isinstance(baseline, Mapping)

    # --- run block -----------------------------------------------------------
    run = {
        "code_revision": _rc(ctx, "code_revision"),
        "engine_version": _rc(ctx, "engine_version"),
        "db_snapshot_identity": _rc(ctx, "db_snapshot_identity"),
        "source_schema_version": INPUT_SCHEMA_VERSION,
        "contract_version": CONTRACT_VERSION,
        "projection_version": (
            _pstr(baseline.get("projection_version"))
            if usable_baseline else NOT_RECORDED),
        "adapter_version": (
            _pstr(baseline.get("adapter_version"))
            if usable_baseline else NOT_RECORDED),
        "core_adapter_version": (
            _pstr(baseline.get("core_adapter_version"))
            if usable_baseline else ""),
        "projector_version": PROJECTOR_VERSION,
        "query_params": {
            "ir_version": IR_SCHEMA_VERSION,
            "defect_type": defect_type,
            "file_path": file,
            "enable_deref": bool(record.get("enable_deref")),
        },
        "error": copy.deepcopy(record.get("error")),
        "reason": copy.deepcopy(record.get("reason")),
    }

    # --- facts ---------------------------------------------------------------
    facts: list[dict[str, Any]] = []
    facts.extend(_thread_entry_facts(cc, file))
    facts.extend(_thread_spawn_facts(cc, file))
    facts.extend(_thread_join_facts(cc, file))
    facts.extend(_resource_lifetime_facts(cc, file))
    facts.extend(_may_parallel_facts(cc, file))
    facts.extend(_held_locks_facts(lockset, file))
    facts.extend(copy.deepcopy(binding_info["facts"]))
    _bind_explicit_identity(
        facts, binding_info["unique_event_owner"], event_ids_of=_fact_event_ids)
    _ensure_unique_fact_ids(facts)
    facts.sort(key=lambda f: (f["fact_type"], f["fact_id"],
                              f["candidate_id"] or ""))

    # --- relations -----------------------------------------------------------
    relations: list[dict[str, Any]] = []
    relations.extend(_spawn_join_relations(cc))
    relations.extend(_lockset_relations(lockset))
    relations.extend(_may_call_relations(callrel))
    relations.extend(_deref_relations(deref))
    relations.extend(_same_storage_relations(deref))
    _bind_explicit_identity(
        relations, binding_info["unique_event_owner"],
        event_ids_of=_relation_event_ids)
    relations.sort(key=lambda r: (r["relation_type"], r["relation_id"]))

    # --- candidates / locations (baseline only) ------------------------------
    candidates: list[dict[str, Any]] = copy.deepcopy(binding_info["candidates"])
    locations: list[dict[str, Any]] = copy.deepcopy(binding_info["locations"])

    # --- provenance ----------------------------------------------------------
    provenance: list[dict[str, Any]] = []
    for f in facts:
        provenance.append({
            "target_kind": "fact",
            "fact_id": f["fact_id"],
            "candidate_id": f["candidate_id"],
            "origin": f["provenance"],
            "projection_version": run["projection_version"],
            "adapter_version": run["adapter_version"],
            "contract_version": run["contract_version"],
        })
    for r in relations:
        provenance.append({
            "target_kind": "relation",
            "fact_id": r["relation_id"],
            "candidate_id": r["candidate_id"],
            "origin": r["provenance"],
            "projection_version": run["projection_version"],
            "adapter_version": run["adapter_version"],
            "contract_version": run["contract_version"],
        })
    provenance.sort(key=lambda p: (p["target_kind"], p["fact_id"],
                                   p["candidate_id"] or "", p["origin"]))

    # --- coverage ------------------------------------------------------------
    fact_types = {t: sum(1 for f in facts if f["fact_type"] == t)
                  for t in FACT_TYPES}
    relation_types = {t: sum(1 for r in relations if r["relation_type"] == t)
                      for t in RELATION_TYPES}
    confidence: dict[str, int] = {}
    for f in facts:
        confidence[f["confidence"]] = confidence.get(f["confidence"], 0) + 1
    for r in relations:
        confidence[r["confidence"]] = confidence.get(r["confidence"], 0) + 1
    coverage: dict[str, Any] = {
        "fact_types": fact_types,
        "relation_types": relation_types,
        "confidence": confidence,
        "not_produced": list(NOT_PRODUCED),
        "candidate_binding": {
            "mode": binding_info["mode"],
            "candidate_count": len(candidates),
            "location_count": len(locations),
            "baseline_status": binding_info["baseline_status"],
            "reason": binding_info["reason"],
        },
    }
    if binding_info["has_source_location"]:
        coverage["source_location"] = copy.deepcopy(
            binding_info["source_location"])

    # --- limitations ---------------------------------------------------------
    limitations = _limitations(record, facts, binding_info)

    status = _pstr(record.get("status"))
    bundle_status = _STATUS_TO_BUNDLE.get(status, "failed")

    return {
        "ir_schema_version": IR_SCHEMA_VERSION,
        "bundle_status": bundle_status,
        "run": run,
        "candidates": candidates,
        "claims": [],
        "facts": facts,
        "relations": relations,
        "locations": locations,
        "provenance": provenance,
        "coverage": coverage,
        "limitations": limitations,
        "source_envelope": copy.deepcopy(record),
    }


# ---------------------------------------------------------------------------
# validator
# ---------------------------------------------------------------------------


def validate_evidence_ir_v2(evidence: Any) -> list[str]:
    """Validate a Canonical Evidence IR V2 structure (empty list == valid).

    Structural only: 10 blocks, per-block required fields, version separation
    (``ir_schema_version="2"`` / ``run.projector_version="2"``), typed
    fact/relation vocabularies, per-type confidence limits (no may_parallel /
    held_locks definite, no GUARDED_BY / HAPPENS_BEFORE relation, DEREF
    three-state), nullable ``candidate_id``, and explicit degradation.
    """
    probs: list[str] = []
    if not isinstance(evidence, Mapping):
        return ["ir is not a mapping"]

    if evidence.get("ir_schema_version") != IR_SCHEMA_VERSION:
        probs.append("bad ir_schema_version: %r (expected %r)"
                     % (evidence.get("ir_schema_version"), IR_SCHEMA_VERSION))
    for block in IR_BLOCKS:
        if block not in evidence:
            probs.append("missing IR block: " + block)

    if "bundle_status" not in evidence:
        probs.append("missing bundle_status")
    elif evidence.get("bundle_status") not in BUNDLE_STATUSES:
        probs.append("bad bundle_status: %r" % (evidence.get("bundle_status"),))

    probs.extend(_validate_run(evidence.get("run")))
    probs.extend(_validate_candidates(evidence.get("candidates")))
    probs.extend(_validate_claims(evidence.get("claims")))
    probs.extend(_validate_facts(evidence.get("facts")))
    probs.extend(_validate_relations(evidence.get("relations")))
    probs.extend(_validate_locations(evidence.get("locations")))
    probs.extend(_validate_provenance(evidence.get("provenance")))
    probs.extend(_validate_coverage(evidence.get("coverage")))
    probs.extend(_validate_limitations(evidence.get("limitations")))
    probs.extend(_validate_source_envelope(evidence.get("source_envelope")))

    probs.extend(_validate_binding(evidence))
    return probs


def _validate_run(run: Any) -> list[str]:
    probs: list[str] = []
    if not isinstance(run, Mapping):
        return ["run is not a mapping"]
    required = (
        "code_revision", "engine_version", "db_snapshot_identity",
        "source_schema_version", "contract_version", "projection_version",
        "adapter_version", "core_adapter_version", "projector_version",
        "query_params", "error", "reason",
    )
    for k in required:
        if k not in run:
            probs.append("run missing " + k)

    for k in ("code_revision", "engine_version", "db_snapshot_identity"):
        if run.get(k) in (None, ""):
            probs.append("run.%s must be %r when absent (got %r)"
                         % (k, NOT_RECORDED, run.get(k)))

    if run.get("projector_version") != PROJECTOR_VERSION:
        probs.append("run.projector_version must be %r (got %r)"
                     % (PROJECTOR_VERSION, run.get("projector_version")))
    if run.get("projector_version") == run.get("projection_version"):
        probs.append("run.projector_version must not equal run.projection_version")

    if run.get("contract_version") != CONTRACT_VERSION:
        probs.append("run.contract_version must be %r (got %r)"
                     % (CONTRACT_VERSION, run.get("contract_version")))
    if run.get("query_params") is None:
        probs.append("run.query_params must be an object, got null")
    return probs


def _validate_candidates(candidates: Any) -> list[str]:
    probs: list[str] = []
    if not isinstance(candidates, list):
        return ["candidates is not a list"]
    ids: list[str] = []
    for i, c in enumerate(candidates):
        if not isinstance(c, Mapping):
            probs.append("candidates[%d] is not a mapping" % i)
            continue
        if "id" not in c:
            probs.append("candidates[%d] missing id" % i)
        else:
            cid = str(c.get("id") or "")
            if not cid:
                probs.append("candidates[%d].id is empty" % i)
            else:
                ids.append(cid)
        if "candidate_key" in c:
            candidate_key = str(c.get("candidate_key") or "")
            if not candidate_key:
                probs.append("candidates[%d].candidate_key is empty" % i)
            elif candidate_key != str(c.get("id") or ""):
                probs.append("candidates[%d].candidate_key != id" % i)
        for k in ("defect_type", "identity", "subject"):
            if k not in c:
                probs.append("candidates[%d] missing %s" % (i, k))
        if "primary_anchor" not in c:
            probs.append("candidates[%d] missing primary_anchor" % i)
    if len(ids) != len(set(ids)):
        probs.append("duplicate candidate.id")
    return probs


def _validate_claims(claims: Any) -> list[str]:
    probs: list[str] = []
    if not isinstance(claims, list):
        return ["claims is not a list"]
    for i, cl in enumerate(claims):
        if not isinstance(cl, Mapping):
            probs.append("claims[%d] is not a mapping" % i)
            continue
        if "claim" not in cl:
            probs.append("claims[%d] missing claim" % i)
        if cl.get("status") not in CLAIM_STATUSES:
            probs.append("claims[%d] bad status: %r" % (i, cl.get("status")))
    return probs


def _validate_facts(facts: Any) -> list[str]:
    probs: list[str] = []
    if not isinstance(facts, list):
        return ["facts is not a list"]
    seen_ids: set[str] = set()
    for i, f in enumerate(facts):
        if not isinstance(f, Mapping):
            probs.append("facts[%d] is not a mapping" % i)
            continue
        for k in ("fact_id", "fact_type", "candidate_id", "confidence",
                  "payload"):
            if k not in f:
                probs.append("facts[%d] missing %s" % (i, k))
                continue
        fact_type = f.get("fact_type")
        if fact_type not in FACT_TYPES:
            probs.append("facts[%d] bad fact_type: %r" % (i, fact_type))
            continue
        confidence = f.get("confidence")
        allowed = FACT_CONFIDENCE_BY_TYPE.get(fact_type, ())
        if confidence not in allowed:
            probs.append("facts[%d] bad confidence %r for %s (allowed %r)"
                         % (i, confidence, fact_type, allowed))
        fact_id = str(f.get("fact_id") or "")
        if not fact_id:
            probs.append("facts[%d] empty fact_id" % i)
        elif fact_id in seen_ids:
            probs.append("duplicate fact_id: %s" % fact_id)
        else:
            seen_ids.add(fact_id)
        if not isinstance(f.get("payload"), Mapping):
            probs.append("facts[%d] payload is not a mapping" % i)
    return probs


def _validate_relations(relations: Any) -> list[str]:
    probs: list[str] = []
    if not isinstance(relations, list):
        return ["relations is not a list"]
    for i, r in enumerate(relations):
        if not isinstance(r, Mapping):
            probs.append("relations[%d] is not a mapping" % i)
            continue
        for k in ("relation_id", "relation_type", "confidence", "endpoints",
                  "payload"):
            if k not in r:
                probs.append("relations[%d] missing %s" % (i, k))
                continue
        relation_type = r.get("relation_type")
        if relation_type not in RELATION_TYPES:
            probs.append("relations[%d] bad relation_type: %r"
                         % (i, relation_type))
            continue
        confidence = r.get("confidence")
        allowed = RELATION_CONFIDENCE_BY_TYPE.get(relation_type, ())
        if confidence not in allowed:
            probs.append("relations[%d] bad confidence %r for %s (allowed %r)"
                         % (i, confidence, relation_type, allowed))
        if not isinstance(r.get("endpoints"), list):
            probs.append("relations[%d] endpoints is not a list" % i)
        if not isinstance(r.get("payload"), Mapping):
            probs.append("relations[%d] payload is not a mapping" % i)
    return probs


def _validate_locations(locations: Any) -> list[str]:
    probs: list[str] = []
    if not isinstance(locations, list):
        return ["locations is not a list"]
    for i, loc in enumerate(locations):
        if not isinstance(loc, Mapping):
            probs.append("locations[%d] is not a mapping" % i)
            continue
        for k in ("candidate_id", "file", "line", "semantic_role",
                  "anchor_class"):
            if k not in loc:
                probs.append("locations[%d] missing %s" % (i, k))
        if "candidate_id" in loc and not str(loc.get("candidate_id") or ""):
            probs.append("locations[%d].candidate_id is empty" % i)
    return probs


def _validate_provenance(provenance: Any) -> list[str]:
    probs: list[str] = []
    if not isinstance(provenance, list):
        return ["provenance is not a list"]
    for i, p in enumerate(provenance):
        if not isinstance(p, Mapping):
            probs.append("provenance[%d] is not a mapping" % i)
            continue
        for k in ("target_kind", "fact_id", "origin"):
            if k not in p:
                probs.append("provenance[%d] missing %s" % (i, k))
        if p.get("target_kind") not in ("fact", "relation"):
            probs.append("provenance[%d] bad target_kind: %r"
                         % (i, p.get("target_kind")))
    return probs


def _validate_coverage(coverage: Any) -> list[str]:
    if not isinstance(coverage, Mapping):
        return ["coverage is not a mapping"]
    probs: list[str] = []
    for k in ("fact_types", "relation_types", "confidence", "not_produced"):
        if k not in coverage:
            probs.append("coverage missing " + k)
    if list(coverage.get("not_produced") or []) != list(NOT_PRODUCED):
        probs.append("coverage.not_produced must equal %r (got %r)"
                     % (list(NOT_PRODUCED), coverage.get("not_produced")))
    candidate_binding = coverage.get("candidate_binding")
    if candidate_binding is not None:
        if not isinstance(candidate_binding, Mapping):
            probs.append("coverage.candidate_binding must be an object")
        elif candidate_binding.get("mode") not in CANDIDATE_BINDING_MODES:
            probs.append("coverage.candidate_binding bad mode: %r"
                         % (candidate_binding.get("mode"),))
    return probs


def _validate_limitations(limitations: Any) -> list[str]:
    probs: list[str] = []
    if not isinstance(limitations, list):
        return ["limitations is not a list"]
    for i, item in enumerate(limitations):
        if not isinstance(item, str) or not item:
            probs.append("limitations[%d] must be a non-empty string" % i)
    return probs


def _validate_source_envelope(env: Any) -> list[str]:
    if not isinstance(env, Mapping):
        return ["source_envelope is not a mapping"]
    return []


def _validate_binding(evidence: Mapping[str, Any]) -> list[str]:
    """Nullable-candidate binding: a non-null ``candidate_id`` must reference a
    real candidate id (a null ``candidate_id`` is a valid file-level fact)."""
    probs: list[str] = []
    candidates = evidence.get("candidates")
    cids: set[str] = set()
    if isinstance(candidates, list):
        cids = {str(c.get("id") or "") for c in candidates
                if isinstance(c, Mapping)}

    for kind in ("facts", "relations", "locations"):
        for i, item in enumerate(evidence.get(kind) or []):
            if not isinstance(item, Mapping):
                continue
            cid = item.get("candidate_id")
            if cid is not None and str(cid) not in cids:
                probs.append("%s[%d].candidate_id %r not in candidate ids"
                             % (kind, i, cid))
    return probs


__all__ = [
    "IR_SCHEMA_VERSION",
    "PROJECTOR_VERSION",
    "CONTRACT_VERSION",
    "INPUT_SCHEMA_VERSION",
    "IR_BLOCKS",
    "FACT_TYPES",
    "RELATION_TYPES",
    "FACT_CONFIDENCE_BY_TYPE",
    "RELATION_CONFIDENCE_BY_TYPE",
    "NOT_PRODUCED",
    "CANDIDATE_BINDING_FILE_LEVEL_ONLY",
    "CANDIDATE_BINDING_CANDIDATE_BOUND",
    "CANDIDATE_BINDING_REQUESTED_BUT_UNAVAILABLE",
    "CANDIDATE_BINDING_MODES",
    "assemble_ir_v2",
    "validate_evidence_ir_v2",
]
