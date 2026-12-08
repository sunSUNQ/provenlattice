"""Acceptance tests for Minimal Graph Suggest V1 (issue-pilot #180, M01-M32).

The synthetic cases freeze the verdict contract and its fail-closed edges; one
end-to-end case runs the real ``full_index`` / ``analyze_scope`` /
``query_defect_candidates`` chain (plus a graph fact slice) so the evaluator is
also exercised against facts the engine actually publishes.
"""

import copy
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from provenlattice.defect_query import query_defect_candidates
from provenlattice.evidence_projection import candidate_suggest as cs
from provenlattice.fact_slice import FactSliceRequest, build_fact_slice
from provenlattice.graph import full_index
from provenlattice.orchestrator import analyze_scope

SOURCE = """\
#include <stdlib.h>
int f01(int n) {
    char *p = malloc(64);
    if (!p) return -1;
    free(p);
    free(p);
    return n;
}
"""

FACT = {
    "event": "RELEASE",
    "method": "f01",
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
        "discriminator": "d#0",
        "subject": "p",
        "subject_identity": "symbol:p",
        "method": "f01",
        "span": "src/t.c:6-6",
    }
    value.update(overrides)
    return value


def slice_value(status="ok", *, candidate_coverage=None, truncation=None,
                limitations=(), slice_id="fs:test"):
    return {
        "slice_id": slice_id,
        "coverage": {"status": status},
        "candidate_coverage": candidate_coverage or {},
        "truncation": truncation or {"truncated": False, "critical_path_truncated": False},
        "limitations": list(limitations),
    }


class IdentityTests(unittest.TestCase):
    """M01/M02/M03."""

    def test_m01_evidence_id_wins(self):
        result = cs.evaluate_candidate(candidate())
        self.assertEqual(result["candidate_id"], "E-DEFECT-" + "a" * 24)
        self.assertFalse(result["candidate_id_synthetic"])

    def test_m02_missing_evidence_id_is_synthetic_and_deterministic(self):
        value = candidate(evidence_id=None)
        first = cs.evaluate_candidate(value)
        second = cs.evaluate_candidate(value)
        self.assertTrue(first["candidate_id_synthetic"])
        self.assertTrue(first["candidate_id"].startswith("cs:"))
        self.assertEqual(first["candidate_id"], second["candidate_id"])

    def test_m03_invalid_candidate_fails_closed(self):
        cases = [
            {key: val for key, val in candidate().items() if key != "defect_key"},
            candidate(anchor=""),
            candidate(facts="not-a-list"),
            candidate(resolution_status="maybe"),
        ]
        for value in cases:
            with self.subTest(value=value):
                with self.assertRaises(cs.CandidateSuggestError) as caught:
                    cs.evaluate_candidate(value)
                self.assertEqual(caught.exception.code, "invalid_candidate")


class SliceTests(unittest.TestCase):
    """M04-M10."""

    def test_m04_absent_slice_allows_confirm(self):
        result = cs.evaluate_candidate(candidate(), None)
        self.assertEqual(result["verdict"], cs.CONFIRM)
        self.assertEqual(result["coverage_status"], "absent")
        self.assertIn("slice_absent", result["limitations"])

    def test_m05_empty_slice_defers(self):
        result = cs.evaluate_candidate(candidate(), slice_value("empty"))
        self.assertEqual(result["verdict"], cs.DEFER)
        self.assertEqual(result["decision_reason"], cs.DEFER_EMPTY)

    def test_m06_unsupported_slice_defers(self):
        result = cs.evaluate_candidate(candidate(), slice_value("unsupported_only"))
        self.assertEqual(result["decision_reason"], cs.DEFER_UNSUPPORTED)

    def test_m07_failed_slice_states_defer_stale(self):
        for status in ("stale", "not_built", "failed", "timeout"):
            with self.subTest(status=status):
                result = cs.evaluate_candidate(candidate(), slice_value(status))
                self.assertEqual(result["verdict"], cs.DEFER)
                self.assertEqual(result["decision_reason"], cs.DEFER_STALE)

    def test_m08_critical_truncation_defers(self):
        slice_ = slice_value("partial", truncation={
            "truncated": True, "critical_path_truncated": True})
        result = cs.evaluate_candidate(candidate(), slice_)
        self.assertEqual(result["decision_reason"], cs.DEFER_CRITICAL_PATH_TRUNCATED)

    def test_m09_candidate_not_in_defect_slice_defers(self):
        slice_ = slice_value("ok", candidate_coverage={
            "OTHER": {"status": "ok", "critical_path_truncated": False}})
        result = cs.evaluate_candidate(candidate(), slice_)
        self.assertEqual(result["decision_reason"], cs.DEFER_CANDIDATE_NOT_IN_SLICE)

    def test_m10_non_critical_partial_truncation_allows_confirm(self):
        slice_ = slice_value("partial", truncation={
            "truncated": True, "critical_path_truncated": False})
        result = cs.evaluate_candidate(candidate(), slice_)
        self.assertEqual(result["verdict"], cs.CONFIRM)


class VerdictTests(unittest.TestCase):
    """M11-M16."""

    def test_m11_resolved_with_support_confirms(self):
        result = cs.evaluate_candidate(candidate())
        self.assertEqual(result["verdict"], cs.CONFIRM)
        self.assertEqual(result["decision_reason"], "confirmed_by_supporting_facts")
        self.assertTrue(result["supporting_facts"])
        self.assertEqual(result["refuting_facts"], [])

    def test_m12_no_positive_facts_defers(self):
        result = cs.evaluate_candidate(candidate(facts=[]))
        self.assertEqual(result["decision_reason"], cs.DEFER_NO_POSITIVE_SUPPORT)

    def test_m13_ambiguous_identity_defers(self):
        result = cs.evaluate_candidate(candidate(resolution_status="ambiguous"))
        self.assertEqual(result["decision_reason"], cs.DEFER_INEXACT_IDENTITY)

    def test_m14_unresolved_identity_defers(self):
        result = cs.evaluate_candidate(candidate(resolution_status="unresolved"))
        self.assertEqual(result["decision_reason"], cs.DEFER_UNRESOLVED_IDENTITY)

    def test_m15_decisive_uncertain_defers(self):
        result = cs.evaluate_candidate(candidate(
            uncertain_facts=[{"fact": "may_parallel", "decisive": True}]))
        self.assertEqual(result["decision_reason"], cs.DEFER_MISSING_EVIDENCE)

    def test_m16_missing_evidence_alone_never_refutes(self):
        result = cs.evaluate_candidate(candidate(
            facts=[], missing_evidence=["no free path was found"]))
        self.assertEqual(result["verdict"], cs.DEFER)
        self.assertEqual(result["decision_reason"], cs.DEFER_MISSING_EVIDENCE)
        self.assertNotEqual(result["verdict"], cs.REFUTE)


class RefutationTests(unittest.TestCase):
    """M17-M24."""

    def test_m17_complete_refutation_refutes(self):
        result = cs.evaluate_candidate(candidate(facts=[]), refutation_records=[record()])
        self.assertEqual(result["verdict"], cs.REFUTE)
        self.assertEqual(result["decision_reason"], "refuted_by_positive_counter_evidence")
        self.assertEqual(len(result["refuting_facts"]), 1)
        self.assertEqual(result["refuting_facts"][0]["refutation_type"],
                         "control_flow_infeasible")

    def test_m18_partial_refutation_defers(self):
        partial = record(negated_by_fact_id="")
        result = cs.evaluate_candidate(candidate(facts=[]), refutation_records=[partial])
        self.assertEqual(result["verdict"], cs.DEFER)
        self.assertEqual(result["decision_reason"], cs.DEFER_PARTIAL_REFUTATION)
        self.assertEqual(result["refuting_facts"], [])

    def test_m17b_ambiguous_with_complete_refutation_refutes(self):
        result = cs.evaluate_candidate(
            candidate(facts=[], resolution_status="ambiguous"),
            refutation_records=[record()])
        self.assertEqual(result["verdict"], cs.REFUTE)
        self.assertEqual(result["decision_reason"],
                         "refuted_by_positive_counter_evidence")

    def test_m19_non_elimination_reasons_never_refute(self):
        for reason in ("missing_evidence", "empty", "unsupported", "INEXACT", "UNKNOWN"):
            with self.subTest(reason=reason):
                result = cs.evaluate_candidate(
                    candidate(facts=[]), refutation_records=[record(reason=reason)])
                self.assertEqual(result["verdict"], cs.DEFER)
                self.assertNotEqual(result["verdict"], cs.REFUTE)

    def test_m20_support_and_refutation_conflict_defers(self):
        result = cs.evaluate_candidate(candidate(), refutation_records=[record()])
        self.assertEqual(result["verdict"], cs.DEFER)
        self.assertEqual(result["decision_reason"], cs.DEFER_CONFLICTING_EVIDENCE)

    def test_m21_untrusted_provenance_defers(self):
        untrusted = record(provenance="unknown:source")
        result = cs.evaluate_candidate(candidate(facts=[]), refutation_records=[untrusted])
        self.assertEqual(result["decision_reason"], cs.DEFER_UNTRUSTED_SOURCE)

    def test_m22_missing_anchor_span_or_fact_id_is_partial(self):
        cases = [
            record(anchor=""),
            record(span="not-a-span"),
            record(negated_by_fact_id=""),
        ]
        for value in cases:
            with self.subTest(value=value):
                result = cs.evaluate_candidate(
                    candidate(facts=[]), refutation_records=[value])
                self.assertEqual(result["verdict"], cs.DEFER)
                self.assertEqual(result["decision_reason"], cs.DEFER_PARTIAL_REFUTATION)

    def test_m23_no_records_never_refute(self):
        result = cs.evaluate_candidate(candidate(facts=[]))
        self.assertEqual(result["verdict"], cs.DEFER)
        self.assertNotEqual(result["verdict"], cs.REFUTE)

    def test_m24_identity_mismatch_is_ignored(self):
        mismatch = record(anchor="event:other", discriminator="other#0")
        result = cs.evaluate_candidate(candidate(facts=[]), refutation_records=[mismatch])
        self.assertEqual(result["verdict"], cs.DEFER)
        self.assertEqual(result["decision_reason"], cs.DEFER_NO_POSITIVE_SUPPORT)
        self.assertEqual(result["refuting_facts"], [])

    def test_complete_with_partial_or_untrusted_match_defers(self):
        partial = record(negated_by_fact_id="")
        untrusted = record(provenance="unknown:source")
        for extra, reason in ((partial, cs.DEFER_PARTIAL_REFUTATION),
                              (untrusted, cs.DEFER_UNTRUSTED_SOURCE)):
            with self.subTest(reason=reason):
                result = cs.evaluate_candidate(
                    candidate(facts=[]),
                    refutation_records=[record(), extra])
                self.assertEqual(result["verdict"], cs.DEFER)
                self.assertEqual(result["decision_reason"], reason)

    def test_refute_is_not_blocked_by_slice_membership(self):
        slice_ = slice_value(
            "ok", candidate_coverage={"other": {"status": "ok"}})
        result = cs.evaluate_candidate(
            candidate(facts=[]), slice_, refutation_records=[record()])
        self.assertEqual(result["verdict"], cs.REFUTE)
        self.assertEqual(result["decision_reason"],
                         "refuted_by_positive_counter_evidence")

    def test_decisive_uncertainty_blocks_refute(self):
        result = cs.evaluate_candidate(
            candidate(facts=[], uncertain_facts=[
                {"fact": "X", "decisive": True}]),
            refutation_records=[record()])
        self.assertEqual(result["verdict"], cs.DEFER)
        self.assertEqual(result["decision_reason"], cs.DEFER_MISSING_EVIDENCE)
        self.assertIn("decisive_uncertain_fact", result["limitations"])


class TraceAndBatchTests(unittest.TestCase):
    """M25/M26."""

    def test_m25_trace_adds_refs_and_limits_only(self):
        baseline = cs.evaluate_candidate(candidate())
        traced = cs.evaluate_candidate(candidate(), trace=[
            {"step_type": "access", "refs": ["event:trace-1"], "ground": "fact"},
            {"step_type": "limitation", "label": "trace_is_partial",
             "ground": "limitation"},
        ])
        self.assertEqual(traced["verdict"], baseline["verdict"])
        self.assertEqual(traced["decision_reason"], baseline["decision_reason"])
        self.assertIn("event:trace-1", traced["evidence_references"])
        self.assertIn("trace_is_partial", traced["limitations"])

    def test_limitation_grounded_refs_are_not_citations(self):
        traced = cs.evaluate_candidate(candidate(), trace={
            "step_type": "limitation",
            "ground": "limitation",
            "refs": ["event:not-a-citation"],
            "label": "trace_is_partial",
        })
        self.assertNotIn("event:not-a-citation", traced["evidence_references"])
        self.assertIn("trace_is_partial", traced["limitations"])

    def test_m26_batch_is_ordered_deterministic_and_query_free(self):
        candidates = [candidate(evidence_id="E-1"), candidate(evidence_id="E-2")]
        with mock.patch("provenlattice.defect_query.query_defect_candidates") as query:
            first = cs.evaluate_batch(candidates)
            second = cs.evaluate_batch(candidates)
        self.assertEqual(query.call_count, 0)
        self.assertEqual([item["candidate_id"] for item in first], ["E-1", "E-2"])
        self.assertEqual(first, second)

    def test_m26_batch_input_is_not_mutated(self):
        candidates = [candidate()]
        before = copy.deepcopy(candidates)
        cs.evaluate_batch(candidates)
        self.assertEqual(candidates, before)


class AuthorityAndSchemaTests(unittest.TestCase):
    """M27/M28."""

    def test_m27_candidate_facts_are_authoritative(self):
        slice_ = slice_value("ok")
        slice_["facts"] = [{"fact_id": "SLICE-ONLY", "fact_type": "noise"}]
        result = cs.evaluate_candidate(candidate(), slice_)
        self.assertEqual(result["verdict"], cs.CONFIRM)
        self.assertEqual(result["supporting_facts"][0]["point"], "event:aaaa")

    def test_m28_output_schema_is_stable(self):
        result = cs.evaluate_candidate(candidate(facts=[]), refutation_records=[record()])
        self.assertEqual(set(result), {
            "candidate_id", "candidate_id_synthetic", "verdict",
            "supporting_facts", "refuting_facts", "evidence_references",
            "coverage_status", "limitations", "decision_reason", "slice_id",
        })
        self.assertIsInstance(result["candidate_id"], str)
        self.assertIsInstance(result["candidate_id_synthetic"], bool)
        self.assertIsInstance(result["supporting_facts"], list)
        self.assertIsInstance(result["refuting_facts"], list)
        self.assertIsInstance(result["evidence_references"], list)
        self.assertIsInstance(result["coverage_status"], str)
        self.assertIsInstance(result["limitations"], list)
        self.assertIsInstance(result["decision_reason"], str)
        self.assertIsNone(result["slice_id"])
        refutation = result["refuting_facts"][0]
        self.assertEqual(set(refutation), {
            "reason", "refutation_type", "provenance", "negated_by_fact_id",
            "defect_key", "anchor", "discriminator", "subject",
            "subject_identity", "method", "detail", "span",
        })
        self.assertEqual(set(refutation["span"]), {"path", "start_line", "end_line"})


class FailClosedTests(unittest.TestCase):
    """M29."""

    def test_m29_invalid_inputs_raise_stable_codes(self):
        with self.assertRaises(cs.CandidateSuggestError) as caught:
            cs.evaluate_candidate(candidate(), "not-a-slice")
        self.assertEqual(caught.exception.code, "invalid_slice")

        with self.assertRaises(cs.CandidateSuggestError) as caught:
            cs.evaluate_candidate(candidate(), {"candidate_coverage": {}})
        self.assertEqual(caught.exception.code, "invalid_slice")

        with self.assertRaises(cs.CandidateSuggestError) as caught:
            cs.evaluate_candidate(candidate(), refutation_records=["not-a-record"])
        self.assertEqual(caught.exception.code, "invalid_refutation")

        with self.assertRaises(cs.CandidateSuggestError) as caught:
            cs.evaluate_candidate(candidate(), suggest_version="v2")
        self.assertEqual(caught.exception.code, "unsupported_version")

        with self.assertRaises(cs.CandidateSuggestError) as caught:
            cs.evaluate_query_result(["not-a-result"])
        self.assertEqual(caught.exception.code, "invalid_query_result")

        with self.assertRaises(cs.CandidateSuggestError) as caught:
            cs.evaluate_candidate(candidate(), trace=object())
        self.assertEqual(caught.exception.code, "invalid_trace")


class PurityAndRollbackTests(unittest.TestCase):
    """M30/M31/M32."""

    def test_m30_module_is_pure(self):
        source = Path(cs.__file__).read_text(encoding="utf-8")
        import_lines = [
            line.strip() for line in source.splitlines()
            if line.strip().startswith(("import ", "from "))
        ]
        forbidden = (
            "provenlattice", "storage", "defect", "analysis", "query",
            "adapter", "projection", "registry", "ir", "ir_v2", "sqlite3",
            "requests", "urllib", "socket", "subprocess",
        )
        for line in import_lines:
            for token in forbidden:
                self.assertNotIn(token, line, f"forbidden import: {line}")
        for marker in ("open(", "sqlite3", "CREATE" + " TABLE", "os.environ"):
            self.assertNotIn(marker, source, f"impure marker: {marker}")

    def test_m31_module_is_additive(self):
        import provenlattice.evidence_projection as package
        before = list(package.__all__)
        from provenlattice.evidence_projection import candidate_suggest  # noqa: F401
        self.assertEqual(list(package.__all__), before)

    def test_m32_rollback_is_file_deletion_only(self):
        source = Path(cs.__file__).read_text(encoding="utf-8")
        self.assertNotIn("schema_version", source.lower())
        self.assertNotIn("__getattr__", source)


class RealFixtureIntegrationTests(unittest.TestCase):
    """Real engine chain + graph fact slice (issue #180 section 9)."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "repo"
        (self.root / "src").mkdir(parents=True)
        (self.root / "src" / "t.c").write_text(SOURCE, encoding="utf-8")
        self.database = Path(self.temp.name) / "graph.db"
        full_index(self.root, self.database)
        analyze_scope(self.root, "src", ("defect",), database=self.database)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def query(self) -> dict:
        return query_defect_candidates(
            self.root, defect_type="double_free", database=self.database)

    def test_real_candidate_confirms_with_graph_slice(self):
        env = self.query()
        self.assertEqual(env["status"], "available")
        slice_ = build_fact_slice(
            self.root, self.database,
            request=FactSliceRequest(
                "detection", {"kind": "file", "path": "src/t.c"}, kinds=("graph",)))
        results = cs.evaluate_query_result(env, slice_)
        self.assertEqual(len(results), 1)
        result = results[0]
        self.assertEqual(result["verdict"], cs.CONFIRM)
        self.assertEqual(result["decision_reason"], "confirmed_by_supporting_facts")
        self.assertEqual(result["coverage_status"], "ok")
        self.assertEqual(result["slice_id"], slice_["slice_id"])
        self.assertTrue(result["supporting_facts"])
        self.assertIn(result["candidate_id"], result["evidence_references"])
        self.assertEqual(result["evidence_references"][0], "src/t.c:5-5")

    def test_real_candidate_confirms_without_slice(self):
        env = self.query()
        results = cs.evaluate_query_result(env)
        self.assertEqual(results[0]["verdict"], cs.CONFIRM)
        self.assertEqual(results[0]["coverage_status"], "absent")
        self.assertIn("slice_absent", results[0]["limitations"])

    def test_refutation_records_come_from_coverage(self):
        env = self.query()
        env["coverage"]["disqualified_evidence"] = [record(
            anchor=env["candidates"][0]["anchor"],
            discriminator=env["candidates"][0]["discriminator"],
            defect_key=env["candidates"][0]["defect_key"],
            span="src/t.c:5-6",
        )]
        results = cs.evaluate_query_result(env)
        self.assertEqual(results[0]["verdict"], cs.DEFER)
        self.assertEqual(results[0]["decision_reason"], cs.DEFER_CONFLICTING_EVIDENCE)
        self.assertEqual(len(results[0]["refuting_facts"]), 1)


if __name__ == "__main__":
    unittest.main()
