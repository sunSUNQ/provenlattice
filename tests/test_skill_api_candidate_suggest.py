"""Acceptance tests for Skill API Candidate Suggest integration (issue-pilot #181).

S01-S34 exercise the additive facade over the pure MGS evaluator.  The real
fixture uses the actual ``query_defect_candidates`` coverage/elimination shape
so the anchor fallback is tested against source truth, not a design assumption.
"""

import copy
import inspect
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from provenlattice.defect_query import query_defect_candidates
from provenlattice.evidence_projection import candidate_suggest as cs
from provenlattice.evidence_projection import ir, ir_v2, skill_api
from provenlattice.evidence_projection.skill_api import (
    list_skill_capabilities,
    resolve_candidate_suggestion,
    resolve_evidence,
    resolve_fact_slice,
)
from provenlattice.fact_slice import FactSliceRequest, build_fact_slice
from provenlattice.graph import full_index
from provenlattice.orchestrator import analyze_scope


SOURCE = """\
#include <stdlib.h>
void f(char *p, int c) {
    if (c) { free(p); } else { free(p); }
    free(p);
}
"""

FACT = {
    "event": "RELEASE",
    "method": "f",
    "point": "event:aaaa",
    "subject": "p",
    "source": "src/t.c:5-5",
}


def candidate(**overrides):
    value = {
        "defect_key": "4.2",
        "query": "double_free",
        "subject": {"name": "p"},
        "anchor": "event:aaaa",
        "discriminator": "d#0",
        "resolution_status": "resolved",
        "confidence": 0.5,
        "facts": [dict(FACT)],
        "uncertain_facts": [],
        "paths": [],
        "source_evidence": ["src/t.c:5-5"],
        "missing_evidence": [],
        "metadata": {},
        "evidence_id": "E-DEFECT-" + "a" * 24,
    }
    value.update(overrides)
    return value


def record(**overrides):
    value = {
        "reason": "PATH_DISJOINT",
        "provenance": "graph:control_reaches",
        "detail": "the paths cannot meet",
        "defect_key": "4.2",
        "anchor": "event:aaaa",
        "subject": "p",
        "subject_identity": "symbol:p",
        "discriminator": "d#0",
        "storage": "parameter",
        "type": "",
        "method": "f",
        "span": "src/t.c:3-3",
    }
    value.update(overrides)
    return value


def slice_value(status="ok", **overrides):
    value = {
        "slice_id": "fs:test",
        "coverage": {"status": status},
        "candidate_coverage": {},
        "truncation": {"truncated": False, "critical_path_truncated": False},
        "limitations": [],
    }
    value.update(overrides)
    return value


class CandidateSuggestAPITests(unittest.TestCase):
    def make_repo(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name) / "repo"
        database = Path(temp.name) / "graph.db"
        (root / "src").mkdir(parents=True)
        (root / "src" / "t.c").write_text(SOURCE, encoding="utf-8")
        full_index(root, database)
        analyze_scope(root, "src", ("defect",), database=database)
        return root, database

    def graph_slice(self, root, database):
        return resolve_fact_slice(
            root, database,
            selector={"kind": "file", "path": "src/t.c"},
            kinds=("graph",),
        )

    def assert_error(self, envelope, status, error):
        self.assertEqual(envelope["status"], status)
        self.assertEqual(envelope["error"], error)
        self.assertEqual(envelope["suggestions"], [])

    # -- S01-S06 ---------------------------------------------------------

    def test_s01_single_candidate_returns_one_suggestion(self):
        result = resolve_candidate_suggestion("repo", "graph.db", candidates=candidate())
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(result["suggestions"]), 1)
        item = result["suggestions"][0]
        self.assertEqual(item["candidate"]["defect_key"], "4.2")
        self.assertEqual(item["candidate"]["evidence_id"], candidate()["evidence_id"])
        self.assertEqual(item["verdict"], cs.CONFIRM)

    def test_s02_batch_candidates_preserve_order(self):
        first = candidate(evidence_id="E-1")
        second = candidate(evidence_id="E-2")
        result = resolve_candidate_suggestion(
            "repo", "graph.db", candidates=[first, second])
        self.assertEqual(
            [item["candidate_id"] for item in result["suggestions"]],
            ["E-1", "E-2"])
        repeated = resolve_candidate_suggestion(
            "repo", "graph.db", candidates=[first, second])
        self.assertEqual(result, repeated)

    def test_s03_query_result_mode_uses_existing_candidates(self):
        root, database = self.make_repo()
        query_result = query_defect_candidates(
            root, defect_type="double_free", database=database)
        with mock.patch(
                "provenlattice.defect_query.query_defect_candidates",
                side_effect=AssertionError("API must not query")):
            result = resolve_candidate_suggestion(
                root, database, query_result=query_result)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["query_status"], "available")
        self.assertEqual(len(result["suggestions"]), len(query_result["candidates"]))
        self.assertGreater(len(result["suggestions"]), 0)

    def test_s04_query_result_uses_disqualified_evidence(self):
        root, database = self.make_repo()
        query_result = query_defect_candidates(
            root, defect_type="double_free", database=database)
        records = query_result["coverage"]["disqualified_evidence"]
        self.assertTrue(records)
        target = records[0]
        hypothesis = candidate(
            defect_key=target["defect_key"], anchor=target["anchor"],
            discriminator=target["discriminator"], facts=[], evidence_id=None)
        synthetic = {
            "status": "available",
            "candidates": [hypothesis],
            "coverage": {"disqualified_evidence": records},
        }
        result = resolve_candidate_suggestion(
            root, database, query_result=synthetic)
        self.assertEqual(result["suggestions"][0]["verdict"], cs.REFUTE)
        self.assertEqual(len(result["suggestions"][0]["refuting_facts"]), 1)

    def test_s05_candidate_source_conflict(self):
        result = resolve_candidate_suggestion(
            "repo", "graph.db", candidates=candidate(), query_result={})
        self.assert_error(result, "invalid_request", "candidate_source_conflict")

    def test_s06_refutation_source_conflict(self):
        result = resolve_candidate_suggestion(
            "repo", "graph.db", query_result={}, refutation_records=[record()])
        self.assert_error(result, "invalid_request", "refutation_source_conflict")

    # -- S07-S12 ---------------------------------------------------------

    def test_s07_slice_reuse_without_builder_or_query(self):
        root, database = self.make_repo()
        slice_envelope = self.graph_slice(root, database)
        self.assertEqual(slice_envelope["status"], "ok")
        with mock.patch(
                "provenlattice.fact_slice.build_fact_slice",
                side_effect=AssertionError("builder must not run")) as builder, \
                mock.patch(
                    "provenlattice.defect_query.query_defect_candidates",
                    side_effect=AssertionError("query must not run")) as query:
            result = resolve_candidate_suggestion(
                root, database, candidates=candidate(),
                slice=slice_envelope["slice"],
                slice_token=slice_envelope["slice_token"])
        self.assertFalse(builder.called)
        self.assertFalse(query.called)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["slice_status"], "ok")
        self.assertEqual(result["slice_id"], slice_envelope["slice"]["slice_id"])

    def test_s08_slice_token_pairing(self):
        root, database = self.make_repo()
        envelope = self.graph_slice(root, database)
        missing = resolve_candidate_suggestion(
            root, database, candidates=candidate(), slice=envelope["slice"])
        self.assert_error(missing, "invalid_request", "slice_token_required")
        conflict = resolve_candidate_suggestion(
            root, database, candidates=candidate(),
            slice_token=envelope["slice_token"])
        self.assert_error(conflict, "invalid_request", "slice_parameter_conflict")

    def test_s09_invalid_slice_token(self):
        result = resolve_candidate_suggestion(
            "repo", "graph.db", candidates=candidate(),
            slice=slice_value(), slice_token="forged-token")
        self.assert_error(result, "invalid_request", "slice_token_unknown")

    def test_s10_stale_slice_propagated_and_defer(self):
        stale = slice_value("stale")
        envelope = {
            "status": "stale", "slice": stale, "slice_id": stale["slice_id"],
            "error": "generation_changed", "reason": "generation_changed",
        }
        with mock.patch.object(skill_api, "resolve_fact_slice", return_value=envelope):
            result = resolve_candidate_suggestion(
                "repo", "graph.db", candidates=candidate(),
                slice=stale, slice_token="token")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["slice_status"], "stale")
        self.assertIn(result["suggestions"][0]["verdict"], (cs.DEFER,))
        self.assertEqual(
            result["suggestions"][0]["coverage_status"], "stale")

    def test_s11_empty_unsupported_slice_defer(self):
        for status in ("empty", "unsupported_only"):
            with self.subTest(status=status):
                value = slice_value(status)
                envelope = {
                    "status": status, "slice": value,
                    "slice_id": value["slice_id"], "error": None,
                    "reason": None,
                }
                with mock.patch.object(
                        skill_api, "resolve_fact_slice", return_value=envelope):
                    result = resolve_candidate_suggestion(
                        "repo", "graph.db", candidates=candidate(),
                        slice=value, slice_token="token")
                self.assertEqual(result["slice_status"], status)
                self.assertEqual(result["suggestions"][0]["verdict"], cs.DEFER)

    def test_s12_slice_absent_allowed(self):
        result = resolve_candidate_suggestion(
            "repo", "graph.db", candidates=candidate())
        self.assertEqual(result["slice_status"], "absent")
        item = result["suggestions"][0]
        self.assertEqual(item["coverage_status"], "absent")
        self.assertIn("slice_absent", item["limitations"])
        self.assertEqual(item["verdict"], cs.CONFIRM)

    # -- S13-S18 ---------------------------------------------------------

    def test_s13_candidate_summary_fields(self):
        item = resolve_candidate_suggestion(
            "repo", "graph.db", candidates=candidate())["suggestions"][0]
        self.assertEqual(set(item["candidate"]), {
            "defect_key", "query", "subject", "anchor", "discriminator",
            "resolution_status", "confidence", "evidence_id",
        })

    def test_s14_supporting_and_refuting_facts_passthrough(self):
        support = resolve_candidate_suggestion(
            "repo", "graph.db", candidates=candidate())["suggestions"][0]
        direct_support = cs.evaluate_candidate(candidate())
        self.assertEqual(support["supporting_facts"],
                         direct_support["supporting_facts"])
        refute = resolve_candidate_suggestion(
            "repo", "graph.db", candidates=candidate(facts=[]),
            refutation_records=[record()])["suggestions"][0]
        self.assertEqual(refute["verdict"], cs.REFUTE)
        self.assertEqual(len(refute["refuting_facts"]), 1)
        self.assertEqual(refute["refuting_facts"][0]["completeness"], "complete")

    def test_batch_refutation_records_are_materialized(self):
        records = (item for item in [record()])
        result = resolve_candidate_suggestion(
            "repo", "graph.db",
            candidates=[candidate(facts=[], evidence_id="E-1"),
                        candidate(facts=[], evidence_id="E-2")],
            refutation_records=records)
        self.assertEqual(
            [item["verdict"] for item in result["suggestions"]],
            [cs.REFUTE, cs.REFUTE])

    def test_s15_coverage_limitations_reason_passthrough(self):
        result = resolve_candidate_suggestion(
            "repo", "graph.db", candidates=candidate())["suggestions"][0]
        direct = cs.evaluate_candidate(candidate())
        self.assertEqual(result["coverage_status"], direct["coverage_status"])
        self.assertEqual(result["limitations"], direct["limitations"])
        self.assertEqual(result["decision_reason"], direct["decision_reason"])

    def test_s16_refutation_source_location_preserved(self):
        item = resolve_candidate_suggestion(
            "repo", "graph.db", candidates=candidate(facts=[]),
            refutation_records=[record()])["suggestions"][0]
        ref = item["refuting_facts"][0]
        self.assertEqual(ref["negated_by_fact_id"], "event:aaaa")
        self.assertEqual(ref["span"], {
            "path": "src/t.c", "start_line": 3, "end_line": 3})
        self.assertEqual(ref["provenance"], "graph:control_reaches")
        self.assertEqual(ref["completeness"], "complete")

    def test_s17_no_query_build_model(self):
        with mock.patch(
                "provenlattice.defect_query.query_defect_candidates",
                side_effect=AssertionError("no query")) as query, \
                mock.patch(
                    "provenlattice.fact_slice.build_fact_slice",
                    side_effect=AssertionError("no build")) as builder, \
                mock.patch.object(
                    skill_api, "resolve_fact_slice",
                    side_effect=AssertionError("no slice validation")) as slice_call:
            result = resolve_candidate_suggestion(
                "repo", "graph.db", candidates=candidate())
        self.assertFalse(query.called)
        self.assertFalse(builder.called)
        self.assertFalse(slice_call.called)
        self.assertEqual(result["status"], "ok")

    def test_s18_batch_shared_slice_deterministic(self):
        root, database = self.make_repo()
        envelope = self.graph_slice(root, database)
        first = resolve_candidate_suggestion(
            root, database, candidates=[candidate(evidence_id="E-1"),
                                        candidate(evidence_id="E-2")],
            slice=envelope["slice"], slice_token=envelope["slice_token"])
        with mock.patch.object(
                skill_api, "resolve_fact_slice",
                wraps=skill_api.resolve_fact_slice) as reuse:
            second = resolve_candidate_suggestion(
                root, database, candidates=[candidate(evidence_id="E-1"),
                                            candidate(evidence_id="E-2")],
                slice=envelope["slice"], slice_token=envelope["slice_token"])
        self.assertEqual(first, second)
        self.assertEqual(reuse.call_count, 1)
        self.assertEqual(len(second["suggestions"]), 2)

    # -- S19-S26 ---------------------------------------------------------

    def test_s19_invalid_candidate_fail_closed(self):
        result = resolve_candidate_suggestion(
            "repo", "graph.db", candidates={"not": "a candidate"})
        self.assertEqual(result["status"], "invalid_request")
        self.assertEqual(result["error"], "invalid_candidate")
        self.assertEqual(result["suggestions"], [])

    def test_s20_invalid_query_result_fail_closed(self):
        result = resolve_candidate_suggestion(
            "repo", "graph.db", query_result="not-a-mapping")
        self.assertEqual(result["status"], "invalid_request")
        self.assertEqual(result["error"], "invalid_query_result")
        self.assertEqual(result["suggestions"], [])

    def test_s21_mgs_error_mapping(self):
        result = resolve_candidate_suggestion(
            "repo", "graph.db", candidates=candidate(), suggest_version="v2")
        self.assertEqual(result["status"], "invalid_request")
        self.assertEqual(result["error"], "unsupported_version")
        self.assertEqual(result["suggestions"], [])

    def test_s22_manifest_candidate_suggest_additive(self):
        manifest = list_skill_capabilities()
        self.assertEqual(manifest["manifest_version"], "1")
        section = manifest["candidate_suggest"]
        self.assertEqual(section["manifest_version"], "1")
        self.assertEqual(section["suggest_versions_supported"], ["v1"])
        self.assertEqual(section["verdicts"], ["CONFIRM", "REFUTE", "DEFER"])
        self.assertEqual(section["candidate_sources"],
                         ["query_result", "candidates"])
        self.assertEqual(section["refutation_source"],
                         "coverage.disqualified_evidence")
        self.assertTrue(section["slice_reuse"]["requires_slice_token"])

    def test_s23_resolve_evidence_compatibility(self):
        parameters = list(inspect.signature(resolve_evidence).parameters)
        self.assertEqual(parameters, [
            "case_workdir", "database", "defect_type", "target_symbols",
            "run_context", "ir_version", "enable_deref", "file_path", "kwargs",
        ])
        self.assertEqual(
            inspect.signature(resolve_evidence).parameters["ir_version"].default,
            "1")

    def test_s24_resolve_fact_slice_compatibility(self):
        parameters = list(inspect.signature(resolve_fact_slice).parameters)
        self.assertEqual(parameters, [
            "case_workdir", "database", "selector", "kinds", "budget",
            "run_context", "slice_version", "ir_version", "slice",
            "slice_token", "task_type",
        ])
        self.assertEqual(
            inspect.signature(resolve_fact_slice).parameters["slice_version"].default,
            "v1")

    def test_s25_manifest_f24_updated_old_keys(self):
        capabilities = list_skill_capabilities()
        self.assertEqual(
            set(capabilities),
            {"manifest_version", "ir_versions_supported", "ir_v2",
             "defect_types", "anchor_semantics", "status_semantics",
             "fact_slice", "candidate_suggest"})
        self.assertEqual(capabilities["manifest_version"], "1")
        self.assertEqual(capabilities["ir_versions_supported"], ["1", "2"])
        self.assertEqual(capabilities["fact_slice"]["manifest_version"], "1")

    def test_s26_payload_no_full_slice_or_candidate(self):
        result = resolve_candidate_suggestion(
            "repo", "graph.db", candidates=candidate())
        self.assertNotIn("slice", result)
        item = result["suggestions"][0]
        self.assertNotIn("facts", item["candidate"])
        self.assertNotIn("metadata", item["candidate"])
        self.assertNotIn("slice", item)

    # -- S27-S34 ---------------------------------------------------------

    def test_s27_query_status_propagated(self):
        result = resolve_candidate_suggestion(
            "repo", "graph.db",
            query_result={"status": "stale", "candidates": [],
                          "coverage": {}})
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["query_status"], "stale")
        self.assertEqual(result["suggestions"], [])

    def test_s28_shared_trace_passthrough(self):
        baseline = resolve_candidate_suggestion(
            "repo", "graph.db", candidates=candidate())["suggestions"][0]
        traced = resolve_candidate_suggestion(
            "repo", "graph.db", candidates=candidate(),
            trace=[
                {"step_type": "access", "refs": ["event:trace-1"],
                 "ground": "fact"},
                {"step_type": "limitation", "label": "trace_is_partial",
                 "ground": "limitation"},
            ])["suggestions"][0]
        self.assertEqual(traced["verdict"], baseline["verdict"])
        self.assertIn("event:trace-1", traced["evidence_references"])
        self.assertIn("trace_is_partial", traced["limitations"])

    def test_s29_empty_candidates_semantics(self):
        explicit_empty = resolve_candidate_suggestion(
            "repo", "graph.db", candidates=[])
        self.assert_error(explicit_empty, "invalid_request", "empty_candidates")
        query_empty = resolve_candidate_suggestion(
            "repo", "graph.db",
            query_result={"status": "stale", "candidates": [],
                          "coverage": {}})
        self.assertEqual(query_empty["status"], "ok")
        self.assertEqual(query_empty["query_status"], "stale")
        self.assertEqual(query_empty["suggestions"], [])

    def test_s30_rollback_additive(self):
        source = Path(skill_api.__file__).read_text(encoding="utf-8")
        self.assertIn("def resolve_candidate_suggestion", source)
        self.assertNotIn("CREATE" + " TABLE", source)
        self.assertNotIn("candidate_store", source)

    def test_s31_cross_repo_database_token_rejected(self):
        root, database = self.make_repo()
        envelope = self.graph_slice(root, database)
        other_parent = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, other_parent, True)
        other_db = other_parent / "copy.db"
        shutil.copy2(database, other_db)
        db_mismatch = resolve_candidate_suggestion(
            root, other_db, candidates=candidate(),
            slice=envelope["slice"], slice_token=envelope["slice_token"])
        self.assert_error(db_mismatch, "invalid_request", "database_mismatch")
        other_case_parent = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, other_case_parent, True)
        case_mismatch = resolve_candidate_suggestion(
            other_case_parent, database, candidates=candidate(),
            slice=envelope["slice"], slice_token=envelope["slice_token"])
        self.assert_error(case_mismatch, "invalid_request", "case_mismatch")
        generation = envelope["slice"]["run"]["generation"]
        with mock.patch.object(
                skill_api, "_fact_slice_repo_state",
                return_value=("other-repository", generation)):
            repo_mismatch = resolve_candidate_suggestion(
                root, database, candidates=candidate(),
                slice=envelope["slice"], slice_token=envelope["slice_token"])
        self.assert_error(repo_mismatch, "invalid_request", "repo_mismatch")

    def test_s32_stale_generation_token_reuse(self):
        root, database = self.make_repo()
        envelope = self.graph_slice(root, database)
        connection = sqlite3.connect(database)
        try:
            connection.execute(
                "UPDATE repositories SET current_generation = current_generation + 1")
            connection.commit()
        finally:
            connection.close()
        result = resolve_candidate_suggestion(
            root, database, candidates=candidate(),
            slice=envelope["slice"], slice_token=envelope["slice_token"])
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["slice_status"], "stale")
        self.assertEqual(result["suggestions"][0]["verdict"], cs.DEFER)

    def test_s33_disqualified_evidence_actual_schema(self):
        root, database = self.make_repo()
        query_result = query_defect_candidates(
            root, defect_type="double_free", database=database)
        record_value = query_result["coverage"]["disqualified_evidence"][0]
        self.assertEqual(set(record_value), {
            "reason", "provenance", "detail", "defect_key", "anchor",
            "subject", "subject_identity", "discriminator", "storage",
            "type", "method", "span",
        })
        self.assertNotIn("negated_by_fact_id", record_value)
        hypothesis = candidate(
            defect_key=record_value["defect_key"], anchor=record_value["anchor"],
            discriminator=record_value["discriminator"], facts=[], evidence_id=None)
        synthetic = {
            "status": "available", "candidates": [hypothesis],
            "coverage": {"disqualified_evidence": [record_value]},
        }
        item = resolve_candidate_suggestion(
            root, database, query_result=synthetic)["suggestions"][0]
        self.assertEqual(item["verdict"], cs.REFUTE)
        self.assertEqual(
            item["refuting_facts"][0]["negated_by_fact_id"],
            record_value["anchor"])

    def test_s34_mgs_ir_fact_slice_readonly(self):
        self.assertEqual(cs.SUGGEST_VERSION, "v1")
        self.assertEqual(ir.IR_SCHEMA_VERSION, "1")
        self.assertEqual(ir_v2.IR_SCHEMA_VERSION, "2")
        self.assertTrue(callable(cs.evaluate_candidate))
        self.assertTrue(callable(cs.evaluate_batch))
        self.assertTrue(callable(cs.evaluate_query_result))
        self.assertTrue(callable(build_fact_slice))


if __name__ == "__main__":
    unittest.main()
