"""P0-DEV-02A: IR V2 candidate binding from an existing FactBundle.

Covers acceptance Cases 01-10:
01 file-level-only compatibility; 02 single candidate binding; 03 multi-candidate
isolation; 04 unrelated file-level facts stay file-level; 05 invalid/incomplete
identity fail-closed; 06 empty candidate bundle; 07 stale/failed/not_built/
timeout; 08 IR V1 compatibility; 09 call-count invariants; 10 isolation across
generation/database/query reuse.
"""

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from provenlattice.evidence_projection import (
    adapter,
    analyze_shared_access,
    ir,
    ir_v2,
    ir_v2_source,
    skill_api,
)
from provenlattice.graph import full_index
from provenlattice.orchestrator import analyze_scope


def _reader(status="available", payload=None):
    result = dict(payload or {})
    result["status"] = status
    return result


def _serialize(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False)


def _empty_concurrency_context():
    return {
        "thread_entry_points": [], "spawns": [], "joins": [],
        "spawn_join_pairs": [], "resource_lifetime": [], "may_parallel": [],
        "missing_evidence": [], "capability_gaps": [],
    }


def _empty_access_lockset():
    return {"access_locksets": [], "relations": [], "coverage": {}}


def _empty_call_relation():
    return {"call_relations": [], "provenance": {}}


def _empty_deref():
    return {"deref_resolves_to": [], "same_storage": [], "coverage": {}}


def _record(**overrides):
    record = {
        "defect_type": "race_condition",
        "file_path": "src/t.c",
        "status": "available",
        "reason": None,
        "missing": {},
        "concurrency_context": _empty_concurrency_context(),
        "access_lockset": _empty_access_lockset(),
        "call_relation": _empty_call_relation(),
        "deref_resolution": _empty_deref(),
        "baseline_bundle": None,
        "enable_deref": False,
        "error": None,
    }
    record.update(overrides)
    return record


def _candidate_entry(key, *, event_id, source_fact_id=None, file="src/t.c",
                     line=9, span=None, subject="g", identity="global:g",
                     primary_anchor="default"):
    source_fact_id = event_id if source_fact_id is None else source_fact_id
    anchor = primary_anchor
    if primary_anchor == "default":
        anchor = {"file": file, "line": line, "line_span": span or [line, line],
                  "provenance": "candidate.metadata.anchor_span"}
    return {
        "candidate_key": key,
        "evidence_id": "E-" + key,
        "defect_key": "1.1",
        "discriminator": "disc|" + key,
        "identity": identity,
        "subject": subject,
        "primary_anchor": anchor,
        "access_rows": [
            {
                "method": "writer", "file": file, "line": line,
                "kind": "WRITE", "non_atomic": False, "decided": True,
                "owner": "writer", "method_symbol_id": "sym-w",
                "owner_symbol_id": "sym-w", "access_type": "WRITE",
                "line_span": span or [line, line], "event_id": event_id,
                "source_fact_id": source_fact_id,
                "provenance": "candidate.evidence_v2.access",
                "held_locks": [], "candidate_key": key,
            },
        ],
        "release_sites": [],
    }


def _supporting_location(key, *, event_id, source_fact_id=None, file="src/t.c",
                         line=9, span=None, semantic_role="racing_access",
                         anchor_class="supporting", role="shared_accesses",
                         owner="writer", access_type="WRITE"):
    source_fact_id = event_id if source_fact_id is None else source_fact_id
    return {
        "file": file, "line": line, "line_span": span or [line, line],
        "role": role, "semantic_role": semantic_role,
        "anchor_class": anchor_class, "owner": owner,
        "access_type": access_type, "source_fact_id": source_fact_id,
        "event_id": event_id, "provenance": "candidate.facts",
        "candidate_key": key, "held_locks": [],
    }


def _baseline(*, candidates=None, supporting_locations=None, status="ok",
              defect_type="race_condition", request=None,
              include_location_coverage=True):
    bundle = {
        "api_version": "v1.1",
        "schema_version": "2.1",
        "contract_version": "skill-graph-factbundle-contract-v2.1",
        "projection_version": "factbundle-projection-v2.1",
        "adapter_version": "provenlattice-evidence-projection-v1",
        "core_adapter_version": "",
        "status": status,
        "defect_type": defect_type,
        "facts": {},
        "supporting_locations": list(supporting_locations or []),
        "evidence_locations": list(candidates or []),
        "request": request,
    }
    if include_location_coverage:
        bundle["location_coverage"] = {
            "candidates": len(bundle["evidence_locations"]),
            "with_primary_anchor": len(bundle["evidence_locations"]),
            "with_access_locations": len(bundle["evidence_locations"]),
            "with_support_locations": len(bundle["evidence_locations"]),
            "unlocated_candidates": [],
            "by_semantic_role": {"candidate_anchor": len(bundle["evidence_locations"])},
        }
    return bundle


def _baseline_events(bundle):
    events = []
    identities = {}

    def add(container, identity="", subject=""):
        if not isinstance(container, dict):
            return
        event_id = container.get("event_id") or container.get("source_fact_id")
        if not event_id:
            return
        annotations = {}
        if subject not in (None, ""):
            annotations["subject"] = str(subject)
        if identity not in (None, ""):
            annotations["subject_decl"] = str(identity)
        kind = container.get("access_type") or container.get("kind")
        if kind:
            annotations["access_kind"] = str(kind)
        events.append({
            "event_id": event_id,
            "start_line": container.get("line"),
            "file": container.get("file"),
            "annotations": annotations,
        })

    if isinstance(bundle, dict):
        for pc in bundle.get("evidence_locations") or []:
            if not isinstance(pc, dict):
                continue
            key = pc.get("candidate_key")
            identity = pc.get("identity", "")
            subject = pc.get("subject", "")
            if key:
                identities[key] = (identity, subject)
            anchor = pc.get("primary_anchor")
            if isinstance(anchor, dict) and anchor.get("event_id"):
                add(anchor, identity, subject)
            for field in ("access_rows", "release_sites"):
                for row in pc.get(field) or []:
                    add(row, identity, subject)
        for loc in bundle.get("supporting_locations") or []:
            if not isinstance(loc, dict):
                continue
            identity, subject = identities.get(
                loc.get("candidate_key"), ("", ""))
            add(loc, identity, subject)
    unique = {}
    for event in events:
        existing = unique.get(event["event_id"])
        if existing is None:
            unique[event["event_id"]] = event
        else:
            for key, value in event["annotations"].items():
                if value:
                    existing["annotations"].setdefault(key, value)
    return list(unique.values())


def _baseline_locksets(bundle):
    records = {}

    def add(container):
        if not isinstance(container, dict):
            return
        event_id = container.get("event_id") or container.get("source_fact_id")
        if not event_id:
            return
        if "held_locks" not in container or container.get("held_locks") is None:
            return
        locks = container.get("held_locks")
        if not isinstance(locks, list):
            return
        entry = records.setdefault(event_id, {
            "access_event_id": event_id,
            "held_locks": list(locks),
            "event_type": container.get("access_type")
            or container.get("kind") or "",
        })
        if not entry["held_locks"] and locks:
            entry["held_locks"] = list(locks)

    if isinstance(bundle, dict):
        for pc in bundle.get("evidence_locations") or []:
            if not isinstance(pc, dict):
                continue
            for field in ("access_rows", "release_sites"):
                for row in pc.get(field) or []:
                    add(row)
        for loc in bundle.get("supporting_locations") or []:
            add(loc)
    return list(records.values())


def _assemble_with_readers(record_overrides=None, *, baseline_bundle=None,
                           include_candidates=False, repo="repo",
                           database="graph.db", file_path="src/t.c",
                           cc=None, lockset=None, callrel=None, deref=None,
                           analysis=None, target_symbols=()):
    """Run the real source assembler against mocked engine readers."""
    cc = cc if cc is not None else _reader("available", _empty_concurrency_context())
    if lockset is None:
        lockset_payload = _empty_access_lockset()
        lockset_payload["access_locksets"] = _baseline_locksets(baseline_bundle)
        lockset = _reader("available", lockset_payload)
    callrel = callrel if callrel is not None else _reader("available", _empty_call_relation())
    deref = deref if deref is not None else _reader("available", _empty_deref())
    if analysis is None:
        analysis = _reader("available",
                           {"events": _baseline_events(baseline_bundle)})
    with mock.patch.object(ir_v2_source, "query_concurrency_context",
                           return_value=cc), \
         mock.patch.object(ir_v2_source, "query_access_lockset",
                           return_value=lockset), \
         mock.patch.object(ir_v2_source, "query_call_relation",
                           return_value=callrel), \
         mock.patch.object(ir_v2_source, "query_analysis",
                           return_value=analysis), \
         mock.patch.object(ir_v2_source, "build_deref_resolution",
                           return_value=deref):
        input_record = ir_v2_source.assemble_ir_v2_input(
            repo, database, file_path=file_path, defect_type="race_condition",
            baseline_bundle=baseline_bundle,
            include_candidates=include_candidates,
            target_symbols=target_symbols)
        evidence = ir_v2.assemble_ir_v2(input_record)
    return input_record, evidence


class Case01FileLevelOnlyTests(unittest.TestCase):
    def test_no_baseline_keeps_file_level_behavior(self):
        cc = _empty_concurrency_context()
        cc["thread_entry_points"] = ["worker"]
        cc["may_parallel"] = [{
            "identity": "global:g", "subject": "g", "storage": "global",
            "exact": "true", "unresolved": False,
            "owners": ["main", "worker"], "thread_entry_owners": ["worker"],
            "accesses": [
                {"event_id": "a1", "event_type": "READ", "owner": "main",
                 "start_byte": 1, "end_byte": 2, "exact": "true"},
                {"event_id": "a2", "event_type": "WRITE", "owner": "worker",
                 "start_byte": 3, "end_byte": 4, "exact": "true"},
            ],
            "evidence_references": ["a1", "a2"],
            "missing_evidence": [], "candidate_state": "ambiguous",
        }]
        record, evidence = _assemble_with_readers(
            cc=_reader("available", cc))
        self.assertIsNone(record["baseline_bundle"])
        self.assertNotIn("include_candidates", record)
        self.assertNotIn("baseline_unavailable_reason", record)
        self.assertEqual(evidence["candidates"], [])
        self.assertEqual(evidence["locations"], [])
        self.assertEqual({f["fact_type"] for f in evidence["facts"]},
                         {"thread_entry_point", "may_parallel"})
        self.assertTrue(all(f["candidate_id"] is None for f in evidence["facts"]))
        self.assertEqual({r["relation_type"] for r in evidence["relations"]}, set())
        binding = evidence["coverage"]["candidate_binding"]
        self.assertEqual(binding["mode"], "FILE_LEVEL_ONLY")
        self.assertEqual(binding["candidate_count"], 0)
        self.assertEqual(binding["location_count"], 0)
        self.assertIsNone(binding["baseline_status"])
        self.assertEqual(evidence["limitations"], [])
        self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])

    def test_pure_file_level_resolve_evidence_still_works(self):
        with mock.patch.object(ir_v2_source, "query_concurrency_context",
                               return_value=_reader("available", _empty_concurrency_context())), \
             mock.patch.object(ir_v2_source, "query_access_lockset",
                               return_value=_reader("available", _empty_access_lockset())), \
             mock.patch.object(ir_v2_source, "query_call_relation",
                               return_value=_reader("available", _empty_call_relation())), \
             mock.patch.object(ir_v2_source, "query_analysis",
                               return_value=_reader("available")), \
             mock.patch.object(ir_v2_source, "build_deref_resolution",
                               return_value=_empty_deref()), \
             mock.patch.object(adapter, "query_defect",
                               side_effect=AssertionError("V1 adapter called")):
            evidence = skill_api.resolve_evidence(
                "repo", "graph.db", defect_type="race_condition",
                ir_version="2", file_path="src/t.c")
        self.assertEqual(evidence["ir_schema_version"], "2")
        self.assertEqual(evidence["coverage"]["candidate_binding"]["mode"],
                         "FILE_LEVEL_ONLY")
        self.assertEqual(evidence["candidates"], [])
        self.assertEqual(evidence["locations"], [])
        self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])


class Case02SingleCandidateTests(unittest.TestCase):
    def _bundle(self):
        loc_primary = _supporting_location(
            "ck-1", event_id="e1", line=10, span=[10, 10],
            semantic_role="candidate_anchor",
            anchor_class="primary", role="shared_accesses", access_type="")
        loc_race = _supporting_location("ck-1", event_id="e1",
                                        source_fact_id="f1", line=10,
                                        span=[10, 10])
        return _baseline(
            candidates=[_candidate_entry("ck-1", event_id="e1",
                                         source_fact_id="f1", line=10)],
            supporting_locations=[loc_primary, loc_race],
            request={"case_workdir": "repo", "database": "graph.db",
                     "defect_type": "race_condition",
                     "entry": "analyze_shared_access", "target_symbols": []},
        )

    def test_candidate_and_location_fidelity(self):
        bundle = self._bundle()
        record, evidence = _assemble_with_readers(baseline_bundle=bundle)
        self.assertEqual(evidence["coverage"]["candidate_binding"]["mode"],
                         "CANDIDATE_BOUND")
        self.assertEqual([c["id"] for c in evidence["candidates"]], ["ck-1"])
        cand = evidence["candidates"][0]
        self.assertEqual(cand["candidate_key"], "ck-1")
        self.assertEqual(cand["evidence_id"], "E-ck-1")
        self.assertEqual(cand["primary_anchor"], {
            "file": "src/t.c", "line": 10, "line_span": [10, 10],
            "provenance": "candidate.metadata.anchor_span"})
        self.assertEqual(len(evidence["locations"]), 2)
        by_role = {loc["semantic_role"]: loc for loc in evidence["locations"]}
        self.assertEqual(by_role["candidate_anchor"]["anchor_class"], "primary")
        self.assertTrue(by_role["racing_access"]["file"] == "src/t.c")
        self.assertEqual(by_role["racing_access"]["line"], 10)
        self.assertEqual(by_role["racing_access"]["event_id"], "e1")
        self.assertEqual(by_role["racing_access"]["source_fact_id"], "f1")
        self.assertEqual(by_role["racing_access"]["provenance"],
                         "candidate.facts")
        shared = [f for f in evidence["facts"]
                  if f["fact_type"] == "shared_access"]
        self.assertEqual(len(shared), 1)
        self.assertEqual(shared[0]["fact_id"], "f1")
        self.assertEqual(shared[0]["candidate_id"], "ck-1")
        self.assertEqual(shared[0]["file"], "src/t.c")
        self.assertEqual(shared[0]["line"], 10)
        self.assertEqual(shared[0]["line_span"], [10, 10])
        self.assertEqual(shared[0]["provenance"],
                         "candidate.evidence_v2.access")
        self.assertEqual(evidence["coverage"]["source_location"],
                         bundle["location_coverage"])
        self.assertEqual(evidence["run"]["projection_version"],
                         "factbundle-projection-v2.1")
        self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])

    def test_resolve_evidence_v2_with_existing_bundle(self):
        bundle = self._bundle()
        lock_payload = _empty_access_lockset()
        lock_payload["access_locksets"] = _baseline_locksets(bundle)
        with mock.patch.object(ir_v2_source, "query_concurrency_context",
                               return_value=_reader("available", _empty_concurrency_context())), \
             mock.patch.object(ir_v2_source, "query_access_lockset",
                               return_value=_reader("available", lock_payload)), \
             mock.patch.object(ir_v2_source, "query_call_relation",
                               return_value=_reader("available", _empty_call_relation())), \
             mock.patch.object(ir_v2_source, "query_analysis",
                               return_value=_reader(
                                   "available",
                                   {"events": _baseline_events(bundle)})), \
             mock.patch.object(ir_v2_source, "build_deref_resolution",
                               return_value=_empty_deref()), \
             mock.patch.object(adapter, "query_defect",
                               side_effect=AssertionError("defect query called")), \
             mock.patch.object(adapter, "analyze_shared_access",
                               side_effect=AssertionError("factbundle rebuilt")):
            evidence = skill_api.resolve_evidence(
                "repo", "graph.db", defect_type="race_condition",
                ir_version="2", file_path="src/t.c", baseline_bundle=bundle)
        self.assertEqual([c["id"] for c in evidence["candidates"]], ["ck-1"])
        self.assertEqual(len(evidence["locations"]), 2)
        self.assertEqual(evidence["coverage"]["candidate_binding"]["mode"],
                         "CANDIDATE_BOUND")
        self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])


class Case03MultiCandidateIsolationTests(unittest.TestCase):
    def test_two_candidates_are_isolated(self):
        bundle = _baseline(
            candidates=[
                _candidate_entry("ck-a", event_id="e-a", source_fact_id="f-a",
                                 line=9, subject="g", identity="global:g"),
                _candidate_entry("ck-b", event_id="e-b", source_fact_id="f-b",
                                 line=20, subject="h", identity="global:h"),
            ],
            supporting_locations=[
                _supporting_location("ck-a", event_id="e-a", line=9),
                _supporting_location("ck-b", event_id="e-b", line=20),
            ])
        record = _record(baseline_bundle=bundle)
        record["access_lockset"]["access_locksets"] = [
            {"access_event_id": "e-a", "event_type": "WRITE", "owner": "f",
             "owner_symbol_id": "sym-f", "subject": "g", "subject_decl": "global:g",
             "start_line": 9, "end_line": 9, "held_locks": ["lk-a"],
             "limitation": [], "candidate_state": "ambiguous"},
            {"access_event_id": "e-b", "event_type": "WRITE", "owner": "g",
             "owner_symbol_id": "sym-g", "subject": "h", "subject_decl": "global:h",
             "start_line": 20, "end_line": 20, "held_locks": ["lk-b"],
             "limitation": [], "candidate_state": "ambiguous"},
        ]
        evidence = ir_v2.assemble_ir_v2(record)
        self.assertEqual([c["id"] for c in evidence["candidates"]],
                         ["ck-a", "ck-b"])
        self.assertEqual(sorted(l["candidate_id"] for l in evidence["locations"]),
                         ["ck-a", "ck-b"])
        shared = [f for f in evidence["facts"] if f["fact_type"] == "shared_access"]
        owners = {f["fact_id"]: f["candidate_id"] for f in shared}
        self.assertEqual(owners, {"f-a": "ck-a", "f-b": "ck-b"})
        held = {f["fact_id"]: f["candidate_id"] for f in evidence["facts"]
                if f["fact_type"] == "held_locks"}
        self.assertEqual(held, {"e-a": "ck-a", "e-b": "ck-b"})
        self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])

    def test_duplicate_candidate_key_fails_closed(self):
        bundle = _baseline(
            candidates=[
                _candidate_entry("ck-dup", event_id="e1"),
                _candidate_entry("ck-dup", event_id="e2"),
            ],
            supporting_locations=[_supporting_location("ck-dup", event_id="e1")])
        record = _record(baseline_bundle=bundle)
        evidence = ir_v2.assemble_ir_v2(record)
        self.assertEqual(evidence["candidates"], [])
        self.assertEqual(evidence["locations"], [])
        self.assertEqual(evidence["coverage"]["candidate_binding"]["mode"],
                         "CANDIDATE_REQUESTED_BUT_UNAVAILABLE")
        self.assertTrue(any("duplicate_candidate_key" in lim
                            for lim in evidence["limitations"]))
        self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])


class Case04UnrelatedFileLevelFactsTests(unittest.TestCase):
    def test_only_explicit_unique_event_ids_bind(self):
        bundle = _baseline(
            candidates=[_candidate_entry("ck-1", event_id="e1")],
            supporting_locations=[_supporting_location("ck-1", event_id="e1")])
        record = _record(baseline_bundle=bundle)
        # A file-level held_locks fact whose access_event_id is the candidate's
        # cited event -> explicit identity match -> bound.
        # Another held_locks fact / relation / may_parallel fact with unrelated
        # ids (even same subject name) stays file-level.
        record["concurrency_context"]["may_parallel"] = [{
            "identity": "global:g", "subject": "g", "storage": "global",
            "exact": "true", "unresolved": False,
            "owners": ["main", "writer"], "thread_entry_owners": [],
            "accesses": [
                {"event_id": "unrelated-a", "event_type": "READ",
                 "owner": "main", "start_byte": 1, "end_byte": 2, "exact": "true"},
            ],
            "evidence_references": ["unrelated-a"],
            "missing_evidence": [], "candidate_state": "ambiguous",
        }]
        record["access_lockset"]["access_locksets"] = [
            {"access_event_id": "e1", "event_type": "WRITE", "owner": "writer",
             "owner_symbol_id": "sym-w", "subject": "g",
             "subject_decl": "global:g", "start_line": 9, "end_line": 9,
             "held_locks": ["lk1"], "limitation": [],
             "candidate_state": "ambiguous"},
            {"access_event_id": "unrelated-b", "event_type": "WRITE",
             "owner": "other", "owner_symbol_id": "sym-o", "subject": "g",
             "subject_decl": "global:g", "start_line": 30, "end_line": 30,
             "held_locks": ["lk2"], "limitation": [],
             "candidate_state": "ambiguous"},
        ]
        record["access_lockset"]["relations"] = [
            {"relation": "PROTECTS", "lock": "lk1", "access_event_id": "e1",
             "owner": "writer", "owner_symbol_id": "sym-w"},
            {"relation": "PROTECTS", "lock": "lk2",
             "access_event_id": "unrelated-b", "owner": "other",
             "owner_symbol_id": "sym-o"},
        ]
        evidence = ir_v2.assemble_ir_v2(record)
        shared = [f for f in evidence["facts"] if f["fact_type"] == "shared_access"]
        self.assertEqual(len(shared), 1)
        self.assertEqual(shared[0]["candidate_id"], "ck-1")
        self.assertEqual(shared[0]["payload"]["source_fact_id"], "e1")
        held = [f for f in evidence["facts"] if f["fact_type"] == "held_locks"]
        self.assertEqual(
            {f["payload"]["access_event_id"]: f["candidate_id"] for f in held},
            {"e1": "ck-1", "unrelated-b": None})
        self.assertTrue(all(f["fact_id"] != shared[0]["fact_id"]
                            for f in held))
        fact_ids = [f["fact_id"] for f in evidence["facts"]]
        self.assertEqual(len(fact_ids), len(set(fact_ids)))
        may = [f for f in evidence["facts"] if f["fact_type"] == "may_parallel"]
        self.assertEqual(len(may), 1)
        self.assertIsNone(may[0]["candidate_id"])
        protect = {r["payload"].get("access_event_id"): r["candidate_id"]
                   for r in evidence["relations"]
                   if r["relation_type"] == "protect"}
        self.assertEqual(protect, {"e1": "ck-1", "unrelated-b": None})
        # all facts/relations are preserved
        self.assertEqual(len(held), 2)
        self.assertEqual(evidence["coverage"]["candidate_binding"]["mode"],
                         "CANDIDATE_BOUND")
        self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])

    def test_shared_event_owner_is_ambiguous_and_stays_null(self):
        bundle = _baseline(
            candidates=[
                _candidate_entry("ck-a", event_id="e-shared"),
                _candidate_entry("ck-b", event_id="e-shared"),
            ],
            supporting_locations=[
                _supporting_location("ck-a", event_id="e-shared"),
                _supporting_location("ck-b", event_id="e-shared"),
            ])
        record = _record(baseline_bundle=bundle)
        record["access_lockset"]["access_locksets"] = [
            {"access_event_id": "e-shared", "event_type": "WRITE",
             "owner": "writer", "owner_symbol_id": "sym-w", "subject": "g",
             "subject_decl": "global:g", "start_line": 9, "end_line": 9,
             "held_locks": ["lk1"], "limitation": [],
             "candidate_state": "ambiguous"},
        ]
        evidence = ir_v2.assemble_ir_v2(record)
        held = [f for f in evidence["facts"] if f["fact_type"] == "held_locks"]
        self.assertEqual(len(held), 1)
        self.assertIsNone(held[0]["candidate_id"])
        self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])


class Case05InvalidOrIncompleteIdentityTests(unittest.TestCase):
    def test_unresolved_location_preserved_without_fabrication(self):
        bundle = _baseline(
            candidates=[_candidate_entry("ck-1", event_id="e1",
                                         primary_anchor=None)],
            supporting_locations=[
                _supporting_location(
                    "ck-1", event_id="", source_fact_id="",
                    file="", line=0, span=[0, 0],
                    semantic_role="unresolved_location",
                    anchor_class="unresolved", role="shared_accesses",
                    owner="", access_type="UNKNOWN"),
            ])
        record = _record(baseline_bundle=bundle)
        evidence = ir_v2.assemble_ir_v2(record)
        self.assertEqual([c["id"] for c in evidence["candidates"]], ["ck-1"])
        self.assertIsNone(evidence["candidates"][0]["primary_anchor"])
        self.assertEqual(len(evidence["locations"]), 1)
        loc = evidence["locations"][0]
        self.assertEqual(loc["anchor_class"], "unresolved")
        self.assertEqual(loc["semantic_role"], "unresolved_location")
        self.assertEqual(loc["file"], "")
        self.assertEqual(loc["line"], 0)
        self.assertEqual(loc["line_span"], [0, 0])
        self.assertEqual(loc["event_id"], "")
        self.assertEqual(loc["source_fact_id"], "")
        self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])

    def test_missing_access_row_ids_skipped_no_fabrication(self):
        bundle = _baseline(
            candidates=[_candidate_entry("ck-1", event_id="e1")],
            supporting_locations=[_supporting_location("ck-1", event_id="e1")])
        # second row has no event_id / source_fact_id
        bundle["evidence_locations"][0]["access_rows"].append({
            "method": "", "file": "", "line": 0, "kind": "WRITE",
            "non_atomic": False, "decided": False, "event_id": "",
            "source_fact_id": "", "provenance": "candidate.metadata.access",
            "held_locks": [], "candidate_key": "ck-1", "access_type": "WRITE",
            "line_span": [0, 0], "owner": "", "owner_symbol_id": "",
        })
        record = _record(baseline_bundle=bundle)
        evidence = ir_v2.assemble_ir_v2(record)
        shared = [f for f in evidence["facts"] if f["fact_type"] == "shared_access"]
        self.assertEqual([f["fact_id"] for f in shared], ["e1"])
        self.assertEqual(shared[0]["candidate_id"], "ck-1")
        self.assertTrue(any("lacks source_fact_id/event_id" in lim
                            for lim in evidence["limitations"]))
        self.assertEqual([c["id"] for c in evidence["candidates"]], ["ck-1"])
        self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])

    def test_location_without_candidate_key_is_skipped(self):
        bundle = _baseline(
            candidates=[_candidate_entry("ck-1", event_id="e1")],
            supporting_locations=[
                _supporting_location("ck-1", event_id="e1"),
                {"file": "src/x.c", "line": 2, "role": "r",
                 "semantic_role": "racing_access", "anchor_class": "supporting",
                 "owner": "o", "access_type": "WRITE", "source_fact_id": "x",
                 "event_id": "x", "provenance": "p"},
            ])
        evidence = ir_v2.assemble_ir_v2(_record(baseline_bundle=bundle))
        self.assertEqual(len(evidence["locations"]), 1)
        self.assertEqual(evidence["locations"][0]["candidate_id"], "ck-1")
        self.assertTrue(any("candidate_key unbound; skipped" in lim
                            for lim in evidence["limitations"]))
        self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])

    def test_supporting_location_missing_ids_preserved_with_limitation(self):
        bundle = _baseline(
            candidates=[_candidate_entry("ck-1", event_id="e1")],
            supporting_locations=[
                _supporting_location(
                    "ck-1", event_id="", source_fact_id="", line=11,
                    span=[11, 11], semantic_role="racing_access",
                    anchor_class="supporting")])
        evidence = ir_v2.assemble_ir_v2(_record(baseline_bundle=bundle))
        self.assertEqual(len(evidence["locations"]), 1)
        loc = evidence["locations"][0]
        self.assertEqual(loc["event_id"], "")
        self.assertEqual(loc["source_fact_id"], "")
        self.assertEqual(loc["line"], 11)
        self.assertFalse(loc.get("id_fabricated", False))
        self.assertTrue(any("lacks event_id/source_fact_id" in lim
                            for lim in evidence["limitations"]))
        self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])

    def test_candidate_without_key_fails_closed(self):
        bad_candidate = _candidate_entry("ck-1", event_id="e1")
        bad_candidate["candidate_key"] = ""
        bundle = _baseline(
            candidates=[bad_candidate],
            supporting_locations=[_supporting_location("ck-1", event_id="e1")])
        record = _record(baseline_bundle=bundle)
        record["concurrency_context"]["thread_entry_points"] = ["worker"]
        evidence = ir_v2.assemble_ir_v2(record)
        self.assertEqual(evidence["candidates"], [])
        self.assertEqual(evidence["locations"], [])
        self.assertEqual(evidence["coverage"]["candidate_binding"]["mode"],
                         "CANDIDATE_REQUESTED_BUT_UNAVAILABLE")
        self.assertTrue(any("missing_candidate_key" in lim
                            for lim in evidence["limitations"]))
        # file-level facts are still preserved
        self.assertEqual({f["fact_type"] for f in evidence["facts"]},
                         {"thread_entry_point"})
        self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])


class Case06EmptyCandidateBundleTests(unittest.TestCase):
    def test_empty_bundle_returns_no_candidates_and_keeps_file_level_facts(self):
        bundle = _baseline(candidates=[], supporting_locations=[], status="empty")
        record = _record(baseline_bundle=bundle)
        record["concurrency_context"]["thread_entry_points"] = ["worker"]
        evidence = ir_v2.assemble_ir_v2(record)
        self.assertEqual(evidence["candidates"], [])
        self.assertEqual(evidence["locations"], [])
        self.assertEqual(evidence["coverage"]["candidate_binding"]["mode"],
                         "CANDIDATE_BOUND")
        self.assertEqual(evidence["coverage"]["candidate_binding"]["baseline_status"],
                         "empty")
        self.assertEqual({f["fact_type"] for f in evidence["facts"]},
                         {"thread_entry_point"})
        self.assertEqual(evidence["bundle_status"], "ok")
        self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])


class Case07TerminalBaselineStatusTests(unittest.TestCase):
    def test_abnormal_baseline_statuses_never_bind_candidates(self):
        for status in ("stale", "failed", "not_built", "timeout"):
            with self.subTest(status=status):
                bundle = _baseline(
                    candidates=[_candidate_entry("ck-1", event_id="e1")],
                    supporting_locations=[_supporting_location("ck-1", event_id="e1")],
                    status=status)
                record = _record(baseline_bundle=bundle)
                record["concurrency_context"]["thread_entry_points"] = ["worker"]
                evidence = ir_v2.assemble_ir_v2(record)
                self.assertEqual(evidence["candidates"], [])
                self.assertEqual(evidence["locations"], [])
                self.assertEqual(evidence["coverage"]["candidate_binding"]["mode"],
                                 "CANDIDATE_REQUESTED_BUT_UNAVAILABLE")
                self.assertEqual(
                    evidence["coverage"]["candidate_binding"]["baseline_status"],
                    status)
                self.assertTrue(any(
                    "CANDIDATE_REQUESTED_BUT_UNAVAILABLE" in lim
                    and status in lim for lim in evidence["limitations"]))
                self.assertEqual({f["fact_type"] for f in evidence["facts"]},
                                 {"thread_entry_point"})
                self.assertIsNone(evidence["facts"][0]["candidate_id"])
                self.assertNotEqual(evidence["bundle_status"], "empty")
                self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])

    def test_explicit_request_without_bundle_is_unavailable(self):
        record = _record(include_candidates=True)
        evidence = ir_v2.assemble_ir_v2(record)
        self.assertEqual(evidence["candidates"], [])
        self.assertEqual(evidence["locations"], [])
        self.assertEqual(evidence["coverage"]["candidate_binding"]["mode"],
                         "CANDIDATE_REQUESTED_BUT_UNAVAILABLE")
        self.assertIn("CANDIDATE_REQUESTED_BUT_UNAVAILABLE",
                      evidence["limitations"][0])
        self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])

    def test_explicit_include_candidates_via_api_without_bundle(self):
        with mock.patch.object(ir_v2_source, "query_concurrency_context",
                               return_value=_reader("available", _empty_concurrency_context())), \
             mock.patch.object(ir_v2_source, "query_access_lockset",
                               return_value=_reader("available", _empty_access_lockset())), \
             mock.patch.object(ir_v2_source, "query_call_relation",
                               return_value=_reader("available", _empty_call_relation())), \
             mock.patch.object(ir_v2_source, "query_analysis",
                               return_value=_reader("available")), \
             mock.patch.object(ir_v2_source, "build_deref_resolution",
                               return_value=_empty_deref()), \
             mock.patch.object(adapter, "query_defect",
                               side_effect=AssertionError("defect query called")):
            evidence = skill_api.resolve_evidence(
                "repo", "graph.db", defect_type="race_condition",
                ir_version="2", file_path="src/t.c", include_candidates=True)
        self.assertEqual(evidence["candidates"], [])
        self.assertEqual(evidence["locations"], [])
        self.assertEqual(evidence["coverage"]["candidate_binding"]["mode"],
                         "CANDIDATE_REQUESTED_BUT_UNAVAILABLE")
        self.assertTrue(any(
            "CANDIDATE_REQUESTED_BUT_UNAVAILABLE" in lim
            for lim in evidence["limitations"]))
        self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])

    def test_stale_file_level_input_status_is_not_ok(self):
        record = _record(status="stale")
        evidence = ir_v2.assemble_ir_v2(record)
        self.assertEqual(evidence["bundle_status"], "stale")
        self.assertEqual(evidence["candidates"], [])
        self.assertTrue(any("bundle status=stale" in lim
                            for lim in evidence["limitations"]))
        self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])


class Case08IRV1CompatibilityTests(unittest.TestCase):
    def test_ir_v1_default_path_unchanged(self):
        fixture_root = (ir_v2.__file__).rsplit("provenlattice", 1)[0]
        # Load the captured race candidate through a stubbed adapter source,
        # exactly like the pre-existing V1 compatibility tests.
        from pathlib import Path
        fixtures = Path(ir_v2.__file__).with_name("fixtures")
        candidate = json.loads(
            (fixtures / "race_candidate.json").read_text(encoding="utf-8"))
        src = {"status": "ok", "result": {"candidates": [candidate]},
               "error": None, "reason": None}
        with mock.patch.object(adapter, "query_defect",
                               side_effect=lambda *a, **k: copy.deepcopy(src)):
            evidence = skill_api.resolve_evidence(
                "repo", "graph.db", defect_type="race_condition")
        self.assertEqual(evidence["ir_schema_version"], ir.IR_SCHEMA_VERSION)
        self.assertEqual(evidence["run"]["projector_version"], "NOT_APPLICABLE")
        self.assertEqual(ir.validate_evidence_ir_v1(evidence), [])
        self.assertEqual(evidence["relations"], [])
        self.assertEqual(evidence["claims"], [])
        self.assertNotIn("candidate_binding", evidence["coverage"])
        # V1 rejects IR V2-only options instead of silently changing behavior.
        with self.assertRaises(ValueError):
            skill_api.resolve_evidence(
                "repo", "graph.db", defect_type="race_condition",
                baseline_bundle=_baseline())


class Case09CallCountTests(unittest.TestCase):
    def test_no_extra_queries_or_defect_builds(self):
        counts = {"cc": 0, "ql": 0, "qc": 0, "qd": 0, "deref": 0}

        def cc(*a, **k):
            counts["cc"] += 1
            return _reader("available", _empty_concurrency_context())

        def ql(*a, **k):
            counts["ql"] += 1
            payload = _empty_access_lockset()
            payload["access_locksets"] = list(locksets)
            return _reader("available", payload)

        def qc(*a, **k):
            counts["qc"] += 1
            return _reader("available", _empty_call_relation())

        def qd(*a, **k):
            counts["qd"] += 1
            return _reader("available", {"events": list(events)})

        def deref(*a, **k):
            counts["deref"] += 1
            return _empty_deref()

        bundle = _baseline(
            candidates=[_candidate_entry("ck-1", event_id="e1")],
            supporting_locations=[_supporting_location("ck-1", event_id="e1")])
        events = _baseline_events(bundle)
        locksets = _baseline_locksets(bundle)
        with mock.patch.object(ir_v2_source, "query_concurrency_context",
                               side_effect=cc), \
             mock.patch.object(ir_v2_source, "query_access_lockset",
                               side_effect=ql), \
             mock.patch.object(ir_v2_source, "query_call_relation",
                               side_effect=qc), \
             mock.patch.object(ir_v2_source, "query_analysis",
                               side_effect=qd), \
             mock.patch.object(ir_v2_source, "build_deref_resolution",
                               side_effect=deref), \
             mock.patch.object(adapter, "query_defect",
                               side_effect=AssertionError("defect query called")), \
             mock.patch.object(adapter, "analyze_shared_access",
                               side_effect=AssertionError("FactBundle rebuilt")):
            evidence = skill_api.resolve_evidence(
                "repo", "graph.db", defect_type="race_condition",
                ir_version="2", file_path="src/t.c", baseline_bundle=bundle)
        self.assertEqual(counts, {"cc": 1, "ql": 1, "qc": 1, "qd": 1, "deref": 1})
        self.assertEqual([c["id"] for c in evidence["candidates"]], ["ck-1"])
        self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])


class Case10IsolationTests(unittest.TestCase):
    def test_cross_database_and_workspace_bundle_reuse_is_rejected(self):
        bundle = _baseline(
            candidates=[_candidate_entry("ck-1", event_id="e1")],
            supporting_locations=[_supporting_location("ck-1", event_id="e1")],
            request={"case_workdir": "/path/repo-a",
                     "database": "/path/db-a/codegraph.db",
                     "defect_type": "race_condition"})
        record, evidence = _assemble_with_readers(
            baseline_bundle=bundle, repo="/path/repo-b", database="/path/db-b/codegraph.db")
        self.assertEqual(evidence["candidates"], [])
        self.assertEqual(evidence["locations"], [])
        self.assertEqual(evidence["coverage"]["candidate_binding"]["mode"],
                         "CANDIDATE_REQUESTED_BUT_UNAVAILABLE")
        self.assertTrue(any("baseline_case_workdir_mismatch" in lim
                            for lim in evidence["limitations"]))
        self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])

    def test_cross_defect_type_bundle_reuse_is_rejected(self):
        bundle = _baseline(
            candidates=[_candidate_entry("ck-1", event_id="e1")],
            supporting_locations=[_supporting_location("ck-1", event_id="e1")],
            defect_type="race_condition")
        record = _record(defect_type="double_free", baseline_bundle=bundle)
        evidence = ir_v2.assemble_ir_v2(record)
        self.assertEqual(evidence["candidates"], [])
        self.assertEqual(evidence["coverage"]["candidate_binding"]["mode"],
                         "CANDIDATE_REQUESTED_BUT_UNAVAILABLE")
        self.assertTrue(any("baseline_defect_type_mismatch" in lim
                            for lim in evidence["limitations"]))
        self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])

    def test_repeated_calls_do_not_leak_or_mutate_bundle(self):
        bundle_a = _baseline(
            candidates=[_candidate_entry("ck-a", event_id="e-a")],
            supporting_locations=[_supporting_location("ck-a", event_id="e-a")])
        bundle_b = _baseline(
            candidates=[_candidate_entry("ck-b", event_id="e-b")],
            supporting_locations=[_supporting_location("ck-b", event_id="e-b")])
        snapshot_a = copy.deepcopy(bundle_a)
        first = ir_v2.assemble_ir_v2(_record(baseline_bundle=bundle_a))
        second = ir_v2.assemble_ir_v2(_record(baseline_bundle=bundle_b))
        third = ir_v2.assemble_ir_v2(_record())
        self.assertEqual([c["id"] for c in first["candidates"]], ["ck-a"])
        self.assertEqual([c["id"] for c in second["candidates"]], ["ck-b"])
        self.assertEqual(third["candidates"], [])
        self.assertEqual(third["coverage"]["candidate_binding"]["mode"],
                         "FILE_LEVEL_ONLY")
        self.assertEqual(_serialize(snapshot_a), _serialize(bundle_a))
        self.assertEqual(_serialize(first), _serialize(
            ir_v2.assemble_ir_v2(_record(baseline_bundle=bundle_a))))


class Case11ReviewIdentityRegressionTests(unittest.TestCase):
    def _bundle(self, **request_overrides):
        request = {
            "case_workdir": "repo",
            "database": "graph.db",
            "defect_type": "race_condition",
            "entry": "analyze_shared_access",
            "target_symbols": [],
        }
        request.update(request_overrides)
        return _baseline(
            candidates=[_candidate_entry("ck-1", event_id="e1")],
            supporting_locations=[_supporting_location("ck-1", event_id="e1")],
            request=request)

    def test_default_and_explicit_default_database_are_equivalent(self):
        bundle = self._bundle(database=None)
        _, evidence = _assemble_with_readers(
            baseline_bundle=bundle, repo="repo", database=None)
        self.assertEqual(evidence["coverage"]["candidate_binding"]["mode"],
                         "CANDIDATE_BOUND")
        self.assertEqual([c["id"] for c in evidence["candidates"]], ["ck-1"])
        self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])

        import os
        from pathlib import Path
        explicit_default = str(
            Path(os.getcwd()) / "repo" / ".provenlattice" / "codegraph.db")
        bundle_explicit = self._bundle(database=explicit_default)
        _, evidence = _assemble_with_readers(
            baseline_bundle=bundle_explicit, repo="repo", database=None)
        self.assertEqual(evidence["coverage"]["candidate_binding"]["mode"],
                         "CANDIDATE_BOUND")
        self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])

    def test_effective_database_mismatch_rejects_both_directions(self):
        default_baseline = self._bundle(database=None)
        _, evidence = _assemble_with_readers(
            baseline_bundle=default_baseline, repo="repo",
            database="other.db")
        self.assertEqual(evidence["candidates"], [])
        self.assertEqual(evidence["locations"], [])
        self.assertEqual(evidence["coverage"]["candidate_binding"]["mode"],
                         "CANDIDATE_REQUESTED_BUT_UNAVAILABLE")
        self.assertTrue(any("baseline_database_mismatch" in lim
                            for lim in evidence["limitations"]))
        self.assertFalse(any(f["fact_type"] == "shared_access"
                             for f in evidence["facts"]))
        self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])

        explicit_baseline = self._bundle(database="other.db")
        _, evidence = _assemble_with_readers(
            baseline_bundle=explicit_baseline, repo="repo", database=None)
        self.assertEqual(evidence["candidates"], [])
        self.assertEqual(evidence["locations"], [])
        self.assertEqual(evidence["coverage"]["candidate_binding"]["mode"],
                         "CANDIDATE_REQUESTED_BUT_UNAVAILABLE")
        self.assertTrue(any("baseline_database_mismatch" in lim
                            for lim in evidence["limitations"]))
        self.assertFalse(any(f["fact_type"] == "shared_access"
                             for f in evidence["facts"]))
        self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])

    def test_query_identity_mismatches_reject_reuse(self):
        cases = [
            ("baseline_query_entry_mismatch",
             self._bundle(entry="analyze_double_free"), ()),
            ("baseline_request_defect_type_mismatch",
             self._bundle(defect_type="double_free"), ()),
            ("baseline_target_symbols_mismatch",
             self._bundle(target_symbols=["foo"]), ("bar",)),
        ]
        for reason, bundle, symbols in cases:
            with self.subTest(reason=reason):
                _, evidence = _assemble_with_readers(
                    baseline_bundle=bundle, target_symbols=symbols)
                self.assertEqual(evidence["candidates"], [])
                self.assertEqual(evidence["locations"], [])
                self.assertEqual(
                    evidence["coverage"]["candidate_binding"]["mode"],
                    "CANDIDATE_REQUESTED_BUT_UNAVAILABLE")
                self.assertTrue(any(reason in lim
                                    for lim in evidence["limitations"]))
                self.assertFalse(any(f["fact_type"] == "shared_access"
                                     for f in evidence["facts"]))
                self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])

    def test_snapshot_mismatch_or_absence_rejects_baseline(self):
        bundle = self._bundle()
        cases = [
            ("baseline_snapshot_event_missing", {"events": []}),
            ("baseline_snapshot_event_missing",
             {"events": [{"event_id": "other", "start_line": 9}]}),
            ("baseline_snapshot_line_mismatch",
             {"events": [{"event_id": "e1", "start_line": 99}]}),
            ("baseline_snapshot_file_unverifiable",
             {"events": [{"event_id": "e1", "start_line": 9,
                          "file": "src/other.c"}]}),
            ("baseline_snapshot_unavailable:events_missing", {}),
        ]
        for reason, payload in cases:
            with self.subTest(reason=reason, payload=payload):
                _, evidence = _assemble_with_readers(
                    baseline_bundle=bundle,
                    analysis=_reader("available", payload))
                self.assertEqual(evidence["candidates"], [])
                self.assertEqual(evidence["locations"], [])
                self.assertEqual(
                    evidence["coverage"]["candidate_binding"]["mode"],
                    "CANDIDATE_REQUESTED_BUT_UNAVAILABLE")
                self.assertTrue(any(reason in lim
                                    for lim in evidence["limitations"]))
                self.assertFalse(any(f["fact_type"] == "shared_access"
                                     for f in evidence["facts"]))
                self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])

    def test_snapshot_match_allows_binding(self):
        bundle = self._bundle()
        _, evidence = _assemble_with_readers(
            baseline_bundle=bundle,
            analysis=_reader("available", {"events": [
                {"event_id": "e1", "start_line": 9, "file": "src/t.c",
                 "annotations": {"subject": "g",
                                 "subject_decl": "global:g",
                                 "access_kind": "WRITE"}}]}))
        self.assertEqual(evidence["coverage"]["candidate_binding"]["mode"],
                         "CANDIDATE_BOUND")
        self.assertEqual([c["id"] for c in evidence["candidates"]], ["ck-1"])
        self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])

    def test_explicit_child_candidate_key_conflict_rejects_binding(self):
        for field, label in (("access_rows", "access_row"),
                             ("release_sites", "release_site")):
            with self.subTest(field=field):
                bundle = self._bundle()
                pc = bundle["evidence_locations"][0]
                if field == "release_sites":
                    pc["release_sites"] = [{
                        "candidate_key": pc["candidate_key"],
                        "file": "src/t.c", "line": 9,
                        "source_fact_id": "r1", "event_id": "r1",
                        "provenance": "candidate.release",
                    }]
                child = pc[field][0]
                child["candidate_key"] = "ck-other"
                record = _record(baseline_bundle=bundle)
                record["access_lockset"]["access_locksets"] = [{
                    "access_event_id": "e1", "event_type": "WRITE",
                    "owner": "writer", "owner_symbol_id": "sym-w",
                    "subject": "g", "subject_decl": "global:g",
                    "start_line": 9, "end_line": 9,
                    "held_locks": ["lk1"], "limitation": [],
                    "candidate_state": "ambiguous",
                }]
                evidence = ir_v2.assemble_ir_v2(record)
                self.assertEqual(evidence["candidates"], [])
                self.assertEqual(evidence["locations"], [])
                self.assertEqual(
                    evidence["coverage"]["candidate_binding"]["mode"],
                    "CANDIDATE_REQUESTED_BUT_UNAVAILABLE")
                self.assertTrue(any(
                    ("baseline_%s_candidate_key_conflict:ck-1!=ck-other"
                     % label) in lim
                    for lim in evidence["limitations"]))
                self.assertFalse(any(f["fact_type"] == "shared_access"
                                     for f in evidence["facts"]))
                held = [f for f in evidence["facts"]
                        if f["fact_type"] == "held_locks"]
                self.assertEqual(len(held), 1)
                self.assertIsNone(held[0]["candidate_id"])
                self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])

    def test_duplicate_projected_fact_ids_are_unique_and_deterministic(self):
        bundle = _baseline(
            candidates=[
                _candidate_entry("ck-a", event_id="e-shared",
                                 source_fact_id="e-shared", line=9),
                _candidate_entry("ck-b", event_id="e-shared",
                                 source_fact_id="e-shared", line=9,
                                 subject="h", identity="global:h"),
            ],
            supporting_locations=[
                _supporting_location("ck-a", event_id="e-shared", line=9),
                _supporting_location("ck-b", event_id="e-shared", line=9),
            ])
        record = _record(baseline_bundle=bundle)
        record["access_lockset"]["access_locksets"] = [{
            "access_event_id": "e-shared", "event_type": "WRITE",
            "owner": "writer", "owner_symbol_id": "sym-w",
            "subject": "g", "subject_decl": "global:g",
            "start_line": 9, "end_line": 9,
            "held_locks": ["lk1"], "limitation": [],
            "candidate_state": "ambiguous",
        }]
        first = ir_v2.assemble_ir_v2(record)
        second = ir_v2.assemble_ir_v2(record)
        self.assertEqual(_serialize(first), _serialize(second))
        facts = first["facts"]
        shared = [f for f in facts if f["fact_type"] == "shared_access"]
        held = [f for f in facts if f["fact_type"] == "held_locks"]
        self.assertEqual(len(shared), 2)
        self.assertEqual(len(held), 1)
        self.assertEqual(len(facts), 3)
        fact_ids = [f["fact_id"] for f in facts]
        self.assertEqual(len(fact_ids), len(set(fact_ids)))
        self.assertEqual({f["candidate_id"] for f in shared},
                         {"ck-a", "ck-b"})
        self.assertTrue(all(
            f["payload"]["source_fact_id"] == "e-shared" for f in shared))
        self.assertEqual(held[0]["payload"]["access_event_id"], "e-shared")
        self.assertIsNone(held[0]["candidate_id"])
        self.assertEqual(ir_v2.validate_evidence_ir_v2(first), [])

    def test_validator_rejects_duplicate_fact_ids(self):
        bundle = self._bundle()
        record = _record(baseline_bundle=bundle)
        record["access_lockset"]["access_locksets"] = [{
            "access_event_id": "e1", "event_type": "WRITE",
            "owner": "writer", "owner_symbol_id": "sym-w",
            "subject": "g", "subject_decl": "global:g",
            "start_line": 9, "end_line": 9,
            "held_locks": ["lk1"], "limitation": [],
            "candidate_state": "ambiguous",
        }]
        evidence = ir_v2.assemble_ir_v2(record)
        self.assertGreaterEqual(len(evidence["facts"]), 2)
        evidence["facts"][1]["fact_id"] = evidence["facts"][0]["fact_id"]
        problems = ir_v2.validate_evidence_ir_v2(evidence)
        self.assertTrue(any("duplicate fact_id" in p for p in problems))

    def test_lockset_consistency_order_insensitive_and_missing_vs_empty(self):
        def with_locks(bundle, locks):
            bundle["evidence_locations"][0]["access_rows"][0]["held_locks"] = list(locks)
            for loc in bundle["supporting_locations"]:
                if loc.get("event_id"):
                    loc["held_locks"] = list(locks)
            return bundle

        def lockset_payload(records):
            payload = _empty_access_lockset()
            payload["access_locksets"] = records
            return _reader("available", payload)

        # Known empty baseline set matches a known empty current record.
        bundle = self._bundle()
        _, evidence = _assemble_with_readers(
            baseline_bundle=bundle,
            lockset=lockset_payload([
                {"access_event_id": "e1", "held_locks": []}]))
        self.assertEqual(evidence["coverage"]["candidate_binding"]["mode"],
                         "CANDIDATE_BOUND")

        # Order-independent set equality for non-empty lock sets.
        bundle = with_locks(self._bundle(), ["global:a", "global:b"])
        _, evidence = _assemble_with_readers(
            baseline_bundle=bundle,
            lockset=lockset_payload([
                {"access_event_id": "e1",
                 "held_locks": ["global:b", "global:a"]}]))
        self.assertEqual(evidence["coverage"]["candidate_binding"]["mode"],
                         "CANDIDATE_BOUND")
        self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])

        # Different lock set -> unavailable with explicit mismatch reason.
        bundle = with_locks(self._bundle(), ["global:other"])
        _, evidence = _assemble_with_readers(
            baseline_bundle=bundle,
            lockset=lockset_payload([
                {"access_event_id": "e1", "held_locks": ["global:guard"]}]))
        self.assertEqual(evidence["candidates"], [])
        self.assertEqual(evidence["locations"], [])
        self.assertEqual(evidence["coverage"]["candidate_binding"]["mode"],
                         "CANDIDATE_REQUESTED_BUT_UNAVAILABLE")
        self.assertTrue(any(
            "baseline_snapshot_lockset_mismatch:e1" in lim
            and "global:other" in lim and "global:guard" in lim
            for lim in evidence["limitations"]))
        self.assertFalse(any(f["fact_type"] == "shared_access"
                             for f in evidence["facts"]))
        self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])

        # Missing current record / missing held_locks field is not known empty.
        bundle = with_locks(self._bundle(), [])
        for records in ([], [{"access_event_id": "e1"}],
                        [{"access_event_id": "e1", "held_locks": None}]):
            with self.subTest(records=records):
                _, evidence = _assemble_with_readers(
                    baseline_bundle=bundle,
                    lockset=lockset_payload(records))
                self.assertEqual(evidence["candidates"], [])
                self.assertEqual(
                    evidence["coverage"]["candidate_binding"]["mode"],
                    "CANDIDATE_REQUESTED_BUT_UNAVAILABLE")
                self.assertTrue(any(
                    "baseline_snapshot_lockset_missing:e1" in lim
                    for lim in evidence["limitations"]))
                self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])

        # Missing baseline held_locks field is not treated as known empty.
        bundle = self._bundle()
        bundle["evidence_locations"][0]["access_rows"][0].pop("held_locks")
        for loc in bundle["supporting_locations"]:
            if loc.get("event_id"):
                loc.pop("held_locks", None)
        _, evidence = _assemble_with_readers(
            baseline_bundle=bundle,
            lockset=lockset_payload([
                {"access_event_id": "e1", "held_locks": []}]))
        self.assertEqual(evidence["candidates"], [])
        self.assertEqual(evidence["coverage"]["candidate_binding"]["mode"],
                         "CANDIDATE_REQUESTED_BUT_UNAVAILABLE")
        self.assertTrue(any(
            "baseline_snapshot_lockset_missing_in_baseline:e1" in lim
            for lim in evidence["limitations"]))
        self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])

    def test_scoped_symbol_identity_matches_subject_declaration(self):
        bundle = self._bundle()
        bundle["evidence_locations"][0]["identity"] = "symbol:abc#global:g"
        _, evidence = _assemble_with_readers(
            baseline_bundle=bundle,
            analysis=_reader("available", {"events": [{
                "event_id": "e1", "start_line": 9, "file": "src/t.c",
                "annotations": {"subject": "g",
                                "subject_decl": "global:g",
                                "access_kind": "WRITE"},
            }]}))
        self.assertEqual(evidence["coverage"]["candidate_binding"]["mode"],
                         "CANDIDATE_BOUND")
        self.assertEqual([c["id"] for c in evidence["candidates"]], ["ck-1"])
        self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])

    def test_snapshot_subject_and_semantics_mismatch_rejects_baseline(self):
        bundle = self._bundle()
        base_event = {"event_id": "e1", "start_line": 9,
                      "file": "src/t.c"}
        cases = [
            ("baseline_snapshot_subject_mismatch",
             {"annotations": {"subject": "h", "subject_decl": "global:h",
                              "access_kind": "WRITE"}}),
            ("baseline_snapshot_event_semantics_missing", {}),
            ("baseline_snapshot_access_kind_mismatch",
             {"annotations": {"subject": "g", "subject_decl": "global:g",
                              "access_kind": "READ"}}),
        ]
        for reason, extra in cases:
            with self.subTest(reason=reason, extra=extra):
                event = dict(base_event)
                event.update(extra)
                _, evidence = _assemble_with_readers(
                    baseline_bundle=bundle,
                    analysis=_reader("available", {"events": [event]}))
                self.assertEqual(evidence["candidates"], [])
                self.assertEqual(evidence["locations"], [])
                self.assertEqual(
                    evidence["coverage"]["candidate_binding"]["mode"],
                    "CANDIDATE_REQUESTED_BUT_UNAVAILABLE")
                self.assertTrue(any(reason in lim
                                    for lim in evidence["limitations"]))
                self.assertFalse(any(f["fact_type"] == "shared_access"
                                     for f in evidence["facts"]))
                self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])

    def test_malformed_child_lists_fail_closed_in_projector(self):
        for field in ("access_rows", "release_sites"):
            with self.subTest(field=field):
                bundle = self._bundle()
                bundle["evidence_locations"][0][field] = 7
                record = _record(baseline_bundle=bundle)
                record["concurrency_context"]["thread_entry_points"] = ["worker"]
                evidence = ir_v2.assemble_ir_v2(record)
                self.assertEqual(evidence["candidates"], [])
                self.assertEqual(evidence["locations"], [])
                self.assertEqual(
                    evidence["coverage"]["candidate_binding"]["mode"],
                    "CANDIDATE_REQUESTED_BUT_UNAVAILABLE")
                self.assertTrue(any(
                    "baseline_candidate_0_%s_not_list" % field in lim
                    for lim in evidence["limitations"]))
                self.assertFalse(any(f["fact_type"] == "shared_access"
                                     for f in evidence["facts"]))
                self.assertEqual({f["fact_type"] for f in evidence["facts"]},
                                 {"thread_entry_point"})
                self.assertIsNone(evidence["facts"][0]["candidate_id"])
                self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])


RACE_POSITIVE_E2E = """#include <pthread.h>
int shared = 0;
void *writer(void *arg) { shared = 42; return NULL; }
void *reader(void *arg) { return (void *)(long)shared; }
"""

RACE_NEGATIVE_E2E = """void independent(void) {
    int local_a = 1;
    int local_b = 2;
    local_a += local_b;
}
"""

RACE_SECOND_READ_E2E = """#include <pthread.h>
int shared = 0; int second = 0;
void *writer(void *arg) { shared = 42; return NULL; }
void *reader(void *arg) { return (void *)(long)second; }
"""

RACE_ALL_SECOND_E2E = """#include <pthread.h>
int shared = 0; int second = 0;
void *writer(void *arg) { second = 42; return NULL; }
void *reader(void *arg) { return (void *)(long)second; }
"""

RACE_LOCK_OTHER_E2E = """#include <pthread.h>
int shared = 0; pthread_mutex_t other = PTHREAD_MUTEX_INITIALIZER; pthread_mutex_t guard = PTHREAD_MUTEX_INITIALIZER;
void *writer(void *arg) { pthread_mutex_lock(&other); shared = 42; pthread_mutex_unlock(&other); return NULL; }
void *reader(void *arg) { pthread_mutex_lock(&guard); int tmp = shared; pthread_mutex_unlock(&guard); return (void *)tmp; }
"""

RACE_LOCK_GUARD_E2E = RACE_LOCK_OTHER_E2E.replace(
    "pthread_mutex_lock(&other)", "pthread_mutex_lock(&guard)").replace(
    "pthread_mutex_unlock(&other)", "pthread_mutex_unlock(&guard)")


class CandidateBindingE2EBase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "repo"
        self.root.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def index(self, content: str, database=None) -> None:
        path = self.root / "src" / "t.c"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf-8"))
        full_index(self.root, database)
        analyze_scope(self.root, "src", ("defect",), database=database)

    def resolve_v2(self, database, baseline_bundle=None) -> dict:
        kwargs = {}
        if baseline_bundle is not None:
            kwargs["baseline_bundle"] = baseline_bundle
        with mock.patch.object(
                adapter, "query_defect",
                side_effect=AssertionError("extra defect query")), \
             mock.patch.object(
                 adapter, "analyze_shared_access",
                 side_effect=AssertionError("FactBundle rebuilt")):
            return skill_api.resolve_evidence(
                str(self.root), database, defect_type="race_condition",
                ir_version="2", file_path="src/t.c", **kwargs)

    def assert_unavailable(self, evidence: dict, reason: str) -> None:
        self.assertEqual(evidence["candidates"], [])
        self.assertEqual(evidence["locations"], [])
        self.assertFalse(any(f["fact_type"] == "shared_access"
                             for f in evidence["facts"]))
        binding = evidence["coverage"]["candidate_binding"]
        self.assertEqual(binding["mode"],
                         "CANDIDATE_REQUESTED_BUT_UNAVAILABLE")
        self.assertTrue(any("CANDIDATE_REQUESTED_BUT_UNAVAILABLE" in lim
                            and reason in lim
                            for lim in evidence["limitations"]))


class SamePathGenerationE2ETests(CandidateBindingE2EBase):
    def test_old_generation_bundle_cannot_bind_after_reindex(self) -> None:
        database = Path(self.temp.name) / "graph.db"
        self.index(RACE_POSITIVE_E2E, database)
        old_bundle = analyze_shared_access(str(self.root), database)
        self.assertEqual(old_bundle["status"], "ok")
        self.assertEqual(old_bundle["location_coverage"]["candidates"], 1)

        self.index(RACE_NEGATIVE_E2E, database)
        new_bundle = analyze_shared_access(str(self.root), database)
        self.assertEqual(new_bundle["status"], "empty")

        evidence = self.resolve_v2(database, old_bundle)
        self.assert_unavailable(evidence, "baseline_snapshot_event_missing")


class DefaultAndExplicitDatabaseE2ETests(CandidateBindingE2EBase):
    def test_default_and_explicit_database_isolation_both_directions(self) -> None:
        default_db = self.root / ".provenlattice" / "codegraph.db"
        second_db = Path(self.temp.name) / "second.db"

        self.index(RACE_POSITIVE_E2E, None)
        default_bundle = analyze_shared_access(str(self.root), None)
        self.assertEqual(default_bundle["status"], "ok")
        self.assertIsNone(default_bundle["request"]["database"])

        explicit_default_bundle = analyze_shared_access(
            str(self.root), default_db)
        self.assertEqual(explicit_default_bundle["status"], "ok")
        self.assertEqual(explicit_default_bundle["request"]["database"],
                         str(default_db))

        # A default-database baseline resolves against the same default or its
        # explicit path; an explicit-default baseline also resolves against None.
        for database, bundle in (
                (None, default_bundle),
                (None, explicit_default_bundle),
                (default_db, default_bundle),
                (default_db, explicit_default_bundle)):
            with self.subTest(database=database, bundle=id(bundle)):
                evidence = self.resolve_v2(database, bundle)
                self.assertEqual(
                    evidence["coverage"]["candidate_binding"]["mode"],
                    "CANDIDATE_BOUND")
                self.assertEqual(len(evidence["candidates"]), 1)

        # A positive bundle built on a second explicit database must not bind
        # against the default database, even though the file/snapshot matches.
        self.index(RACE_POSITIVE_E2E, second_db)
        second_bundle = analyze_shared_access(str(self.root), second_db)
        self.assertEqual(second_bundle["status"], "ok")
        evidence = self.resolve_v2(None, second_bundle)
        self.assert_unavailable(evidence, "baseline_database_mismatch")

        # The default-database positive bundle must not bind against a second
        # explicit database (here reindexed to the negative snapshot).
        self.index(RACE_NEGATIVE_E2E, second_db)
        evidence = self.resolve_v2(second_db, default_bundle)
        self.assert_unavailable(evidence, "baseline_database_mismatch")


class SubjectSnapshotE2ETests(CandidateBindingE2EBase):
    def test_subject_change_with_same_event_ids_and_lines_rejects_baseline(self) -> None:
        database = Path(self.temp.name) / "graph.db"
        self.index(RACE_POSITIVE_E2E, database)
        old_bundle = analyze_shared_access(str(self.root), database)
        self.assertEqual(old_bundle["status"], "ok")

        self.index(RACE_SECOND_READ_E2E, database)
        new_bundle = analyze_shared_access(str(self.root), database)
        self.assertEqual(new_bundle["status"], "empty")
        pure = self.resolve_v2(database)
        self.assertEqual(pure["coverage"]["candidate_binding"]["mode"],
                         "FILE_LEVEL_ONLY")

        evidence = self.resolve_v2(database, old_bundle)
        self.assert_unavailable(evidence, "baseline_snapshot_subject_mismatch")
        self.assertEqual(evidence["facts"], pure["facts"])
        self.assertEqual(evidence["relations"], pure["relations"])
        self.assertTrue(evidence["facts"])
        self.assertTrue(all(f["candidate_id"] is None
                            for f in evidence["facts"]))
        self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])

        # Renaming the shared object in both accesses also keeps event ids and
        # lines stable; the stale baseline must still be rejected.
        self.index(RACE_ALL_SECOND_E2E, database)
        evidence = self.resolve_v2(database, old_bundle)
        self.assert_unavailable(evidence, "baseline_snapshot_subject_mismatch")
        self.assertTrue(all(f["candidate_id"] is None
                            for f in evidence["facts"]))
        self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])


class MalformedChildListE2ETests(CandidateBindingE2EBase):
    def test_malformed_child_lists_return_unavailable_without_type_error(self) -> None:
        database = Path(self.temp.name) / "graph.db"
        self.index(RACE_POSITIVE_E2E, database)
        bundle = analyze_shared_access(str(self.root), database)
        self.assertEqual(bundle["status"], "ok")
        pure = self.resolve_v2(database)
        for field in ("access_rows", "release_sites"):
            with self.subTest(field=field):
                mutated = copy.deepcopy(bundle)
                mutated["evidence_locations"][0][field] = 7
                evidence = self.resolve_v2(database, mutated)
                self.assert_unavailable(
                    evidence, "baseline_candidate_0_%s_not_list" % field)
                self.assertEqual(evidence["facts"], pure["facts"])
                self.assertTrue(all(f["candidate_id"] is None
                                    for f in evidence["facts"]))
                self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])


class LocksetSnapshotE2ETests(CandidateBindingE2EBase):
    def test_same_generation_locked_positive_binds(self) -> None:
        database = Path(self.temp.name) / "graph.db"
        self.index(RACE_LOCK_OTHER_E2E, database)
        bundle = analyze_shared_access(str(self.root), database)
        self.assertEqual(bundle["status"], "ok")
        evidence = self.resolve_v2(database, bundle)
        self.assertEqual(evidence["coverage"]["candidate_binding"]["mode"],
                         "CANDIDATE_BOUND")
        self.assertEqual(len(evidence["candidates"]), 1)
        self.assertEqual(len(evidence["locations"]), 3)
        shared = [f for f in evidence["facts"]
                  if f["fact_type"] == "shared_access"]
        self.assertEqual(len(shared), 2)
        self.assertGreaterEqual(len(evidence["facts"]), 9)
        self.assertGreaterEqual(len(evidence["relations"]), 1)
        self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])

    def test_lock_set_change_on_same_access_event_rejects_baseline(self) -> None:
        database = Path(self.temp.name) / "graph.db"
        self.index(RACE_LOCK_OTHER_E2E, database)
        old_bundle = analyze_shared_access(str(self.root), database)
        self.assertEqual(old_bundle["status"], "ok")

        self.index(RACE_LOCK_GUARD_E2E, database)
        new_bundle = analyze_shared_access(str(self.root), database)
        self.assertEqual(new_bundle["status"], "empty")
        pure = self.resolve_v2(database)

        evidence = self.resolve_v2(database, old_bundle)
        self.assert_unavailable(evidence, "baseline_snapshot_lockset_mismatch")
        self.assertEqual(evidence["facts"], pure["facts"])
        self.assertEqual(evidence["relations"], pure["relations"])
        self.assertEqual(len(evidence["facts"]), 8)
        self.assertEqual(len(evidence["relations"]), 11)
        self.assertTrue(all(f["candidate_id"] is None
                            for f in evidence["facts"]))
        self.assertEqual(ir_v2.validate_evidence_ir_v2(evidence), [])


if __name__ == "__main__":
    unittest.main()
