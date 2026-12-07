import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from provenlattice.evidence_projection import ir, ir_v2
from provenlattice.fact_slice import (
    FactSliceBudget,
    FactSliceError,
    FactSliceRequest,
    build_fact_slice,
    slice_to_ir_v1,
    slice_to_ir_v2,
)
from provenlattice.graph import full_index


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


SOURCE = """\
def bar():
    return 1


def foo():
    return bar()
"""


def candidate(candidate_id: str, fact_id: str = "F1", *, defect_key: str = "1.1") -> dict:
    return {
        "evidence_id": candidate_id,
        "defect_key": defect_key,
        "query": "race_condition",
        "subject": {"name": "x", "identity": "symbol:x"},
        "anchor": "x",
        "discriminator": "d",
        "resolution_status": "resolved",
        "confidence": 0.9,
        "facts": [
            {"fact_id": fact_id, "fact_type": "READ", "file": "pkg/a.py", "line": 2},
        ],
        "uncertain_facts": [],
        "paths": [],
        "source_evidence": ["E-DEFECT-" + "a" * 24],
        "missing_evidence": [],
        "metadata": {"anchor_span": {"relative_path": "pkg/a.py", "start_line": 2,
                                      "end_line": 2}},
    }


class FactSliceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "repo"
        write(self.root / "pkg" / "a.py", SOURCE)
        self.database = Path(self.temp.name) / "graph.db"
        full_index(self.root, self.database)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def request(self, selector, *, kinds=("graph",), budget=None) -> FactSliceRequest:
        return FactSliceRequest("detection", selector, kinds=kinds, budget=budget)

    def test_symbol_selector_builds_bounded_slice(self) -> None:
        value = build_fact_slice(
            self.root, self.database,
            request=self.request({"kind": "symbol", "symbol": "foo"}),
        )
        self.assertEqual(value["coverage"]["status"], "ok")
        self.assertGreaterEqual(len(value["facts"]), 2)
        self.assertGreaterEqual(len(value["relations"]), 1)
        self.assertTrue(value["slice_id"].startswith("fs:"))
        self.assertEqual(value["run"]["db_snapshot_identity"].split(":")[-1],
                         str(value["run"]["generation"]))
        self.assertGreater(value["budget_usage"]["payload_bytes"], 0)

    def test_symbol_slice_is_deterministic(self) -> None:
        request = self.request({"kind": "symbol", "symbol": "foo"})
        first = build_fact_slice(self.root, self.database, request=request)
        second = build_fact_slice(self.root, self.database, request=request)
        self.assertEqual(first["slice_id"], second["slice_id"])
        self.assertEqual(first["facts"], second["facts"])
        self.assertEqual(first["relations"], second["relations"])

    def test_file_selector_uses_storage_batch(self) -> None:
        value = build_fact_slice(
            self.root, self.database,
            request=self.request({"kind": "file", "path": "pkg/a.py"}),
        )
        self.assertGreaterEqual(len(value["facts"]), 1)
        self.assertEqual(value["coverage"]["status"], "ok")
        self.assertTrue(all(fact["file"] == "pkg/a.py" for fact in value["facts"]
                            if fact["source"] == "graph"))

    def test_analysis_not_built_is_explicit(self) -> None:
        value = build_fact_slice(
            self.root, self.database,
            request=self.request({"kind": "file", "path": "pkg/a.py"},
                                 kinds=("analysis",)),
        )
        self.assertIn("analysis_not_built", value["limitations"])
        self.assertNotEqual(value["coverage"]["status"], "ok")

    def test_invalid_inputs_fail_closed(self) -> None:
        cases = [
            ({"kind": "symbol"}, "invalid_selector"),
            ({"kind": "nope"}, "invalid_selector"),
            ({"kind": "defect_candidate", "candidate_ids": ["C1"],
              "defect_type": "race_condition"}, "invalid_kind_combination"),
        ]
        for selector, code in cases:
            kinds = ("defect", "evidence") if code == "invalid_kind_combination" else ("graph",)
            with self.assertRaises(FactSliceError) as ctx:
                build_fact_slice(self.root, self.database,
                                 request=self.request(selector, kinds=kinds))
            self.assertEqual(ctx.exception.code, code)

    def test_evidence_requires_single_candidate(self) -> None:
        with self.assertRaises(FactSliceError) as ctx:
            build_fact_slice(
                self.root, self.database,
                request=self.request(
                    {"kind": "defect_candidate", "candidate_ids": ["C1", "C2"],
                     "defect_type": "race_condition"}, kinds=("evidence",)),
            )
        self.assertEqual(ctx.exception.code, "evidence_requires_single_candidate")

    def test_batch_candidate_shares_one_fact_and_calls_query_once(self) -> None:
        c1 = candidate("C1", "F1")
        c2 = candidate("C2", "F1")
        c2["evidence_id"] = "C2"
        with mock.patch("provenlattice.fact_slice.query_defect_candidates",
                        return_value={"status": "available", "candidates": [c1, c2]}) as query:
            value = build_fact_slice(
                self.root, self.database,
                request=self.request(
                    {"kind": "defect_candidate", "candidate_ids": ["C1", "C2"],
                     "defect_type": "race_condition"}, kinds=("defect",)),
            )
        self.assertEqual(query.call_count, 1)
        shared = [fact for fact in value["facts"] if fact["fact_id"] == "F1"]
        self.assertEqual(len(shared), 1)
        self.assertEqual(sorted(shared[0]["candidate_ids"]), ["C1", "C2"])
        self.assertEqual(set(value["candidate_coverage"]), {"C1", "C2"})

    def test_budget_truncation_marks_candidate_omitted(self) -> None:
        c1 = candidate("C1", "F1")
        c2 = candidate("C2", "F2")
        c2["evidence_id"] = "C2"
        with mock.patch("provenlattice.fact_slice.query_defect_candidates",
                        return_value={"status": "available", "candidates": [c1, c2]}):
            value = build_fact_slice(
                self.root, self.database,
                request=self.request(
                    {"kind": "defect_candidate", "candidate_ids": ["C1", "C2"],
                     "defect_type": "race_condition"}, kinds=("defect",),
                    budget=FactSliceBudget(max_facts=1, max_relations=1, max_locations=1,
                                           max_payload_bytes=16384)),
            )
        self.assertTrue(value["truncation"]["truncated"])
        self.assertTrue(value["truncation"]["critical_path_truncated"])
        self.assertEqual(value["coverage"]["status"], "partial")
        self.assertTrue(any(item["status"] == "omitted"
                            for item in value["candidate_coverage"].values()))

    def test_generation_change_is_stale(self) -> None:
        with mock.patch("provenlattice.fact_slice._read_generation", return_value=999):
            value = build_fact_slice(
                self.root, self.database,
                request=self.request({"kind": "symbol", "symbol": "foo"}),
            )
        self.assertEqual(value["coverage"]["status"], "stale")
        self.assertIn("generation_changed_during_build", value["limitations"])

    def test_ir_v1_mapping_uses_existing_transformer(self) -> None:
        fixture = (Path(__file__).resolve().parents[1] / "src" / "provenlattice"
                   / "evidence_projection" / "fixtures" / "race_factbundle_v2_1.json")
        bundle = json.loads(fixture.read_text(encoding="utf-8"))
        value = {
            "run": {"code_revision": "rev", "engine_version": "1.8.0",
                    "db_snapshot_identity": "r:1"},
            "_internal": {"factbundle": bundle},
        }
        result = slice_to_ir_v1(value)
        self.assertEqual(ir.validate_evidence_ir_v1(result), [])

    def test_ir_v2_mapping_uses_existing_transformer(self) -> None:
        record = {
            "defect_type": "race_condition",
            "file_path": "pkg/a.py",
            "status": "available",
            "reason": None,
            "missing": {},
            "concurrency_context": {
                "thread_entry_points": [], "spawns": [], "joins": [],
                "spawn_join_pairs": [], "resource_lifetime": [],
                "may_parallel": [], "missing_evidence": [], "capability_gaps": [],
            },
            "access_lockset": {"access_locksets": [], "relations": [], "coverage": {}},
            "call_relation": {"call_relations": [], "provenance": {}},
            "deref_resolution": {"deref_resolves_to": [], "same_storage": [],
                                 "coverage": {}},
            "baseline_bundle": None,
            "enable_deref": False,
            "error": None,
        }
        value = {
            "run": {"code_revision": "rev", "engine_version": "1.8.0",
                    "db_snapshot_identity": "r:1"},
            "_internal": {"ir_v2_input": record},
        }
        result = slice_to_ir_v2(value)
        self.assertEqual(ir_v2.validate_evidence_ir_v2(result), [])

    def test_ir_mapping_without_source_is_fail_closed(self) -> None:
        with self.assertRaises(FactSliceError) as ctx:
            slice_to_ir_v1({"run": {}, "_internal": {}})
        self.assertEqual(ctx.exception.code, "ir_not_supported")
        with self.assertRaises(FactSliceError) as ctx:
            slice_to_ir_v2({"run": {}, "_internal": {}})
        self.assertEqual(ctx.exception.code, "ir_not_supported")


if __name__ == "__main__":
    unittest.main()
