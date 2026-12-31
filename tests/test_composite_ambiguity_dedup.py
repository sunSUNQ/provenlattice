"""PL-06 (#234): task composite ambiguity identity dedup and packaging tests."""
from __future__ import annotations

import copy
import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from provenlattice.context_budget import canonical_serialize
from provenlattice.graph import full_index
from provenlattice.query import (
    COMPOSITE_SCHEMA, GraphQuery, _merge_task_ambiguity,
)

SOURCES = {
    "src/c_one.c": "static int multi_def(int x) {\n    return x + 1;\n}\n",
    "src/c_two.c": "static int multi_def(int x) {\n    return x + 2;\n}\n",
    "src/tasks.py": "".join(
        f"def task_item_{i:02d}(x):\n    return x + {i}\n\n" for i in range(10)),
}


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def canonical_size(value: dict) -> int:
    return len(canonical_serialize(value).encode("utf-8"))


class AmbiguityIdentityMergeTests(unittest.TestCase):
    def test_same_symbol_identity_merges_names_sources_and_location(self) -> None:
        candidate_a = {
            "symbol_id": "s1", "qualified_name": "pkg.foo", "kind": "Function",
            "file": "src\\a.py", "start_line": 10, "end_line": 20,
        }
        candidate_b = {
            "symbol_id": " s1 ", "qualified_name": "pkg.foo", "kind": "Function",
            "file": "src/a.py", "start_line": 10, "end_line": 20,
        }
        ambiguity = [
            {"name": "foo", "source": "query-alpha", "candidates": [candidate_a]},
            {"name": "pkg.foo",
             "sources": [{"term": "foo_term", "origin": "c0"}],
             "entry_source": ["derived_snake"], "candidates": [candidate_b]},
        ]
        candidates = [{
            "name": "foo", "symbol_id": "s1", "qualified_name": "pkg.foo",
            "kind": "Function", "file": "src/a.py", "start_line": 10,
            "end_line": 20, "source": "graph", "entry_source": ["c0_exact"],
        }]
        records, names = _merge_task_ambiguity(ambiguity, candidates)
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(list(record), [
            "symbol_id", "name", "kind", "qualified_name", "source", "status",
            "file", "start_line", "end_line", "names", "sources"])
        self.assertEqual(record["symbol_id"], "s1")
        self.assertEqual(record["name"], "foo")
        self.assertEqual(record["kind"], "Function")
        self.assertEqual(record["qualified_name"], "pkg.foo")
        self.assertEqual(record["source"], "retrieval")
        self.assertEqual(record["status"], "ambiguous")
        self.assertEqual(record["file"], "src/a.py")
        self.assertEqual(record["start_line"], 10)
        self.assertEqual(record["end_line"], 20)
        self.assertEqual(record["names"], ["foo", "pkg.foo"])
        self.assertEqual(names, ["foo", "pkg.foo"])
        self.assertEqual(record["sources"], sorted({
            "retrieval", "query-alpha", "c0", "foo_term", "derived_snake",
            "graph", "c0_exact"}))
        self.assertIn("retrieval", record["sources"])
        self.assertEqual(record["sources"], sorted(record["sources"]))

    def test_same_symbol_missing_optional_fields_fills_canonical_values(self) -> None:
        ambiguity = [
            {"name": "alpha", "candidates": [{"symbol_id": "s1"}]},
            {"name": "beta", "candidates": [{
                "symbol_id": "s1", "qualified_name": "pkg.foo",
                "kind": "Function", "file": "src/a.py", "start_line": 4,
                "end_line": 9}]},
        ]
        records, names = _merge_task_ambiguity(ambiguity, [])
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record["names"], ["alpha", "beta"])
        self.assertEqual(names, ["alpha", "beta"])
        self.assertEqual(record["qualified_name"], "pkg.foo")
        self.assertEqual(record["kind"], "Function")
        self.assertEqual(record["file"], "src/a.py")
        self.assertEqual(record["start_line"], 4)
        self.assertEqual(record["end_line"], 9)
        self.assertEqual(record["sources"], ["retrieval"])

    def test_same_location_without_symbol_merges_alias_names(self) -> None:
        base = {"qualified_name": "pkg.foo", "kind": "Function",
                "file": "src/a.py", "start_line": 1, "end_line": 2}
        ambiguity = [
            {"name": "alpha", "candidates": [dict(base)]},
            {"name": "beta", "candidates": [dict(base)]},
        ]
        records, names = _merge_task_ambiguity(ambiguity, [])
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["names"], ["alpha", "beta"])
        self.assertEqual(records[0]["symbol_id"], None)
        self.assertEqual(names, ["alpha", "beta"])

    def test_duplicate_orders_produce_identical_records_and_bytes(self) -> None:
        c1 = {"symbol_id": "s1", "qualified_name": "A.foo", "kind": "Function",
              "file": "src/a.py", "start_line": 1, "end_line": 2}
        c2 = {"symbol_id": "s2", "qualified_name": "B.foo", "kind": "Function",
              "file": "src/b.py", "start_line": 3, "end_line": 4}
        groups = [
            {"name": "foo-a", "source": "alpha", "candidates": [c1, c2]},
            {"name": "foo-b", "sources": ["beta"], "candidates": [c2, c1]},
        ]
        candidates = [
            {"name": "foo", "symbol_id": "s1", "source": "graph",
             "entry_source": ["c0_exact"]},
            {"name": "foo", "symbol_id": "s2", "source": "text",
             "entry_source": ["bm25"]},
        ]
        baseline, baseline_names = _merge_task_ambiguity(groups, candidates)
        variants = (
            [groups[1], groups[0]],
            [{"name": g["name"], "source": g.get("source"),
              "sources": g.get("sources"),
              "candidates": list(reversed(g["candidates"]))} for g in groups],
            [copy.deepcopy(groups[0]), copy.deepcopy(groups[1])],
        )
        for ambiguity in variants:
            records, names = _merge_task_ambiguity(ambiguity, candidates)
            self.assertEqual(records, baseline)
            self.assertEqual(names, baseline_names)
            self.assertEqual(canonical_serialize(records),
                             canonical_serialize(baseline))

    def test_distinct_identities_are_never_merged(self) -> None:
        # different symbol_ids with identical name/location.
        same_name = {"name": "foo", "qualified_name": "foo", "kind": "Function",
                     "file": "src/a.py", "start_line": 1, "end_line": 2}
        records, _ = _merge_task_ambiguity([{
            "name": "foo", "candidates": [
                {**same_name, "symbol_id": "s1"},
                {**same_name, "symbol_id": "s2"},
            ],
        }], [])
        self.assertEqual(len(records), 2)
        self.assertEqual({r["symbol_id"] for r in records}, {"s1", "s2"})

        # no symbol_id: qualified/kind/file/position each distinguish identity.
        base = {"name": "foo", "qualified_name": "pkg.foo", "kind": "Function",
                "file": "src/a.py", "start_line": 1, "end_line": 2}
        variants = [
            base,
            {**base, "start_line": 5},
            {**base, "end_line": 9},
            {**base, "file": "src/b.py"},
            {**base, "kind": "Method"},
            {**base, "qualified_name": "pkg.bar"},
        ]
        records, _ = _merge_task_ambiguity(
            [{"name": "foo", "candidates": variants}], [])
        self.assertEqual(len(records), len(variants))
        for record in records:
            self.assertIsNone(record["symbol_id"])
            self.assertEqual(record["source"], "retrieval")
            self.assertEqual(record["status"], "ambiguous")
            self.assertIn("file", record)
            self.assertIn("start_line", record)
            self.assertIn("end_line", record)
            self.assertEqual(record["names"], ["foo"])

    def test_empty_malformed_and_single_candidate_inputs_are_stable(self) -> None:
        self.assertEqual(_merge_task_ambiguity([], []), ([], []))
        records, names = _merge_task_ambiguity(
            [None, {"name": "a", "candidates": [None, "bad"]}, {"name": "b"}],
            [])
        self.assertEqual(records, [])
        self.assertEqual(names, ["a", "b"])
        single = {"name": "only", "candidates": [{
            "symbol_id": "s1", "qualified_name": "only", "kind": "Function",
            "file": "src/only.py", "start_line": 7, "end_line": 8}]}
        first = _merge_task_ambiguity([single], [])
        self.assertEqual(first[0][0]["file"], "src/only.py")
        self.assertEqual(first[0][0]["names"], ["only"])
        self.assertEqual(first[0][0]["sources"], ["retrieval"])
        self.assertEqual(first, _merge_task_ambiguity([copy.deepcopy(single)], []))


class CompositeTaskAmbiguityIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temp.name) / "repo"
        for relative, text in SOURCES.items():
            write(cls.root / relative, text)
        cls.database = Path(cls.temp.name) / "graph.db"
        full_index(cls.root, cls.database)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.temp.cleanup()

    def query(self):
        return GraphQuery(self.database)

    def duplicated_payload(self, base: dict, *, reverse: bool = False) -> dict:
        payload = copy.deepcopy(base)
        if not base.get("ambiguity"):
            return payload
        group = base["ambiguity"][0]
        variants = []
        for name, label in (("multi_def", "term-primary"),
                            ("multi_def_alias", "term-alias")):
            item = copy.deepcopy(group)
            item["name"] = name
            item["sources"] = [{"term": label, "origin": "c0"}]
            variants.append(item)
        if reverse:
            variants.reverse()
        payload["ambiguity"] = variants
        return payload

    def task_item_payload(self, base: dict) -> dict:
        payload = copy.deepcopy(base)
        candidate = next(c for c in base["candidates"] if c.get("symbol_id"))
        item = {
            "symbol_id": candidate["symbol_id"],
            "qualified_name": candidate.get("qualified_name") or candidate.get("name"),
            "kind": candidate.get("kind"), "file": candidate.get("file"),
            "start_line": candidate.get("start_line"),
            "end_line": candidate.get("end_line"),
        }
        name = str(candidate.get("name"))
        payload["ambiguity"] = [
            {"name": name + "_alias", "kind": candidate.get("kind"),
             "sources": ["term-alias"],
             "candidates": [dict(item), dict(item)]},
            {"name": name, "kind": candidate.get("kind"),
             "sources": ["term-primary"], "candidates": [dict(item)]},
        ]
        return payload

    def assert_budget_invariants(self, result: dict, requested: int) -> None:
        canonical = canonical_size(result)
        budget = result["budget"]
        self.assertEqual(result["serialized_bytes"], canonical)
        self.assertEqual(budget["serialized_bytes"], canonical)
        self.assertEqual(budget["requested_bytes"], requested)
        self.assertEqual(result["token_estimate"]["estimated"], round(canonical / 4))
        self.assertEqual(result["token_estimate"]["method"], "bytes/4")
        self.assertIn("minimum_legal_bytes", budget)
        self.assertIn("budget_satisfied", budget)
        self.assertIn("exception", budget)
        for key in ("entries", "cursor", "next_record_minimum_bytes"):
            self.assertIn(key, result["continuation"])
        for key in ("truncated", "omitted_by_budget", "next_offset",
                    "omitted_count", "omitted_by_budget_count",
                    "omitted_slice_count", "dedup_slice_count"):
            self.assertIn(key, result["truncation"])
        truncation = result["truncation"]
        self.assertEqual(truncation["omitted_by_budget"]["returned"],
                         len(result["omitted_by_budget"]))
        self.assertEqual(truncation["omitted_by_budget"]["total"],
                         truncation["omitted_by_budget_count"])
        self.assertLessEqual(truncation["omitted_by_budget_count"],
                             truncation["omitted_count"])
        if budget["budget_satisfied"]:
            self.assertIsNone(budget["exception"])
            self.assertLessEqual(canonical, requested)
            self.assertLessEqual(budget["minimum_legal_bytes"], requested)
            self.assertNotEqual(result["budget_status"], "budget_insufficient")
            self.assertNotEqual(result["status"], "budget_insufficient")
        else:
            self.assertEqual(result["budget_status"], "budget_insufficient")
            self.assertEqual(result["status"], "budget_insufficient")
            exception = budget["exception"]
            self.assertTrue(exception)
            self.assertEqual(exception["requested_bytes"], requested)
            self.assertEqual(exception["serialized_bytes"], canonical)
            self.assertEqual(exception["reason"],
                             "requested_below_minimum_legal_response")
            self.assertGreater(exception["minimum_legal_bytes"], requested)
            self.assertEqual(budget["minimum_legal_bytes"],
                             exception["minimum_legal_bytes"])

    def test_composite_task_dedups_real_ambiguity_with_aliases(self) -> None:
        before = hashlib.sha256(self.database.read_bytes()).hexdigest()
        with self.query() as engine:
            base = engine.retrieve("multi_def", limit=15)
            self.assertTrue(base["ambiguity"])
            payload = self.duplicated_payload(base)
            with mock.patch.object(engine, "retrieve", return_value=payload) as fetch:
                result = engine.composite_query("multi_def", query_type="task")
                self.assertEqual(fetch.call_count, 1)
        after = hashlib.sha256(self.database.read_bytes()).hexdigest()
        self.assertEqual(before, after)
        self.assertEqual(result["schema"], COMPOSITE_SCHEMA)
        self.assertEqual(result["query_type"], "task")
        self.assertEqual(result["status"], base["status"])
        unique_ids = {c["symbol_id"] for g in payload["ambiguity"]
                      for c in g["candidates"]}
        self.assertEqual(len(result["ambiguous"]), len(unique_ids))
        self.assertEqual({item["symbol_id"] for item in result["ambiguous"]},
                         unique_ids)
        for item in result["ambiguous"]:
            self.assertEqual(item["source"], "retrieval")
            self.assertEqual(item["status"], "ambiguous")
            self.assertEqual(item["names"], ["multi_def", "multi_def_alias"])
            self.assertEqual(item["name"], "multi_def")
            self.assertTrue(item["qualified_name"])
            self.assertTrue(item["kind"])
            self.assertTrue(item["file"])
            self.assertIsInstance(item["start_line"], int)
            self.assertIsInstance(item["end_line"], int)
            self.assertIn("retrieval", item["sources"])
            self.assertIn("term-primary", item["sources"])
            self.assertIn("term-alias", item["sources"])
            self.assertIn("c0", item["sources"])
        # PL-04/PL-05 candidate identity/source metadata remains consumable.
        matched_candidate = next(
            c for c in base["candidates"] if c.get("symbol_id") in unique_ids)
        matched_record = next(
            item for item in result["ambiguous"]
            if item["symbol_id"] == matched_candidate["symbol_id"])
        self.assertIn(matched_candidate["source"], matched_record["sources"])
        for tag in matched_candidate.get("entry_source") or []:
            self.assertIn(tag, matched_record["sources"])
        nav_pairs = [(u["nav"].get("name"), u["nav"].get("symbol_id"))
                     for u in result["candidates"]]
        allowed = {(c.get("name"), c.get("symbol_id"))
                   for c in base["candidates"]}
        for pair in nav_pairs:
            self.assertIn(pair, allowed)
        self.assert_budget_invariants(result, 6000)
        self.assertEqual(result["budget"]["requested_bytes"], 6000)

    def test_duplicate_groups_and_input_order_do_not_change_bytes(self) -> None:
        with self.query() as engine:
            base = engine.retrieve("multi_def", limit=15)
            group = copy.deepcopy(base["ambiguity"][0])
            payloads = []
            single = copy.deepcopy(base)
            single["ambiguity"] = [group]
            payloads.append(single)
            doubled = copy.deepcopy(base)
            doubled["ambiguity"] = [copy.deepcopy(group), copy.deepcopy(group)]
            payloads.append(doubled)
            variants = self.duplicated_payload(base)
            payloads.append(variants)
            payloads.append(self.duplicated_payload(base, reverse=True))
            outputs = []
            for payload in payloads:
                with mock.patch.object(engine, "retrieve", return_value=payload):
                    outputs.append(engine.composite_query(
                        "multi_def", query_type="task"))
        self.assertEqual(canonical_serialize(outputs[0]),
                         canonical_serialize(outputs[1]))
        self.assertEqual(canonical_serialize(outputs[2]),
                         canonical_serialize(outputs[3]))
        self.assertEqual(len(outputs[1]["ambiguous"]), len(
            {c["symbol_id"] for g in doubled["ambiguity"]
             for c in g["candidates"]}))

    def test_budget_matrix_and_final_object_fixed_point(self) -> None:
        with self.query() as engine:
            base = engine.retrieve("multi_def", limit=15)
            payload = self.duplicated_payload(base)
            with mock.patch.object(engine, "retrieve", return_value=payload):
                results = {}
                for budget in (0, 200, 1200, 3000, 6000, 16000):
                    result = engine.composite_query(
                        "multi_def", query_type="task", context_budget=budget)
                    self.assert_budget_invariants(result, budget)
                    self.assertEqual(result["budget"]["requested_bytes"], budget)
                    results[budget] = result
                self.assertEqual(results[0]["status"], "budget_insufficient")
                self.assertEqual(results[0]["budget_status"],
                                 "budget_insufficient")
                self.assertFalse(results[0]["budget"]["budget_satisfied"])
                self.assertTrue(results[6000]["budget"]["budget_satisfied"])
                self.assertTrue(results[16000]["budget"]["budget_satisfied"])
                minimum = results[0]["budget"]["minimum_legal_bytes"]
                self.assertGreater(minimum, 0)
                forced = engine.composite_query(
                    "multi_def", query_type="task", context_budget=3000)
                self.assert_budget_invariants(forced, 3000)
                self.assertEqual(forced["budget_status"],
                                 "budget_forced_minimal")
                self.assertTrue(forced["budget"]["budget_satisfied"])
                repeated = engine.composite_query(
                    "multi_def", query_type="task", context_budget=6000)
                self.assertEqual(canonical_serialize(results[6000]),
                                 canonical_serialize(repeated))

    def test_pagination_continuation_and_next_record_minimum_bytes(self) -> None:
        with self.query() as engine:
            base = engine.retrieve("task_item", limit=15)
            payload = self.task_item_payload(base)
            with mock.patch.object(engine, "retrieve", return_value=payload):
                page1 = engine.composite_query(
                    "task_item", query_type="task", context_budget=3400)
                self.assert_budget_invariants(page1, 3400)
                cursor = page1["continuation"]["cursor"]
                self.assertIsNotNone(cursor)
                self.assertEqual(page1["truncation"]["next_offset"],
                                 cursor["offset"])
                page2 = engine.composite_query(
                    "task_item", query_type="task", context_budget=3400,
                    continuation=cursor)
                self.assert_budget_invariants(page2, 3400)
                self.assertEqual(page2["ambiguous"], page1["ambiguous"])
                self.assertNotEqual(
                    canonical_serialize(page1["omitted_by_budget"]),
                    canonical_serialize(page2["omitted_by_budget"]))
                self.assertNotEqual(page2["continuation"]["cursor"], cursor)
                initial = engine.composite_query(
                    "task_item", query_type="task", context_budget=300)
                self.assertEqual(initial["status"], "budget_insufficient")
                minimum = initial["continuation"]["next_record_minimum_bytes"]
                self.assertIsInstance(minimum, int)
                self.assertGreater(minimum, 300)
                reissue = engine.composite_query(
                    "task_item", query_type="task", context_budget=minimum)
                self.assert_budget_invariants(reissue, minimum)
                self.assertNotEqual(reissue["status"], "budget_insufficient")
                self.assertTrue(reissue["budget"]["budget_satisfied"])
                self.assertLessEqual(canonical_size(reissue), minimum)

    def test_synthetic_ambiguous_status_keeps_unique_definition_entries(self) -> None:
        with self.query() as engine:
            base = engine.retrieve("multi_def", limit=15)
            payload = self.duplicated_payload(base)
            payload["status"] = "ambiguous"
            with mock.patch.object(engine, "retrieve", return_value=payload):
                result = engine.composite_query("multi_def", query_type="task")
        self.assertEqual(result["status"], "ambiguous")
        entries = [entry for entry in result["continuation"]["entries"]
                   if entry.get("reason") == "ambiguous_candidate_navigation"]
        self.assertEqual(
            [(entry["command"], entry["args"]) for entry in entries],
            [("definition", {"symbol": "multi_def"}),
             ("definition", {"symbol": "multi_def_alias"})])
        self.assertEqual(len(result["ambiguous"]), 2)

    def test_empty_ambiguity_and_existing_modes_remain_compatible(self) -> None:
        with self.query() as engine:
            task_context = engine.task_context("task_item_00")
            symbol_result = engine.composite_query(
                "task_item_00", query_type="symbol")
            task_result = engine.composite_query(
                "task_item_00", query_type="task")
        self.assertIsInstance(task_context, dict)
        self.assertTrue(task_context)
        self.assertEqual(symbol_result["schema"], COMPOSITE_SCHEMA)
        self.assertEqual(symbol_result["query_type"], "symbol")
        self.assertEqual(task_result["schema"], COMPOSITE_SCHEMA)
        self.assertEqual(task_result["query_type"], "task")
        self.assertEqual(task_result["ambiguous"], [])
        self.assertEqual(task_result["status"], "available")
        self.assert_budget_invariants(task_result, 6000)


if __name__ == "__main__":
    unittest.main()
