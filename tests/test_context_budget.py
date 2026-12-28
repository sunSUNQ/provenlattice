"""PL-03 candidate-level context budget contract tests.

Positive: atomic unit assembly; light navigation; identity/source preserved;
real source slices with exact ranges; definition/declaration flag preserved;
slice deduplication; primary-fact protection; explicit omitted_by_budget;
traceable continuation; serialized_bytes measured; token estimate separated;
tiny-budget legal structure; CLI command.
Negative: omitted content is never re-expanded; invalid budget rejected;
absent candidates yield an empty status.
Determinism: repeated calls are byte-identical.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from provenlattice.cli import build_parser, run
from provenlattice.context_budget import assemble_context
from provenlattice.graph import full_index
from provenlattice.query import GraphQuery

IO_SRC = """RETURN_ERROR = 3
# make the stable output buffer mode work here
def make_stable(x):
    return x + RETURN_ERROR
"""
HUB_SRC = """def hub(x):
    return make_stable(x)


def process_buffer(x):
    return x
"""


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def serialize(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def candidates() -> list[dict]:
    """Two graph candidates + one text candidate, ranked (PL-01 shape)."""
    return [
        {"name": "make_stable", "kind": "Function", "file": "src/io.py",
         "start_line": 3, "end_line": 4, "symbol_id": "symbol:aa",
         "source": "graph", "rank": 1, "entry_source": ["c0_exact"]},
        {"name": "hub", "kind": "Function", "file": "src/hub.py",
         "start_line": 1, "end_line": 3, "symbol_id": "symbol:bb",
         "source": "graph", "rank": 2, "entry_source": ["derived_camel"]},
        {"name": "io.py", "kind": "File", "file": "src/io.py",
         "start_line": 1, "end_line": 1, "symbol_id": None,
         "source": "text", "rank": 3, "entry_source": ["bm25"],
         "text_windows": [{"start_line": 2, "end_line": 2,
                           "lines": [{"n": 2, "text": "# make the stable output buffer mode work here"}]}]},
    ]


class ContextBudgetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "repo"
        write(self.root / "src" / "io.py", IO_SRC)
        write(self.root / "src" / "hub.py", HUB_SRC)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def assemble(self, *args, **kwargs) -> dict:
        return assemble_context(candidates(), repo_root=self.root, *args, **kwargs)

    def test_atomic_assembly_with_nav_and_slices(self) -> None:
        result = self.assemble(budget_bytes=10_000)
        self.assertEqual(result["schema"], "pl-03-context-budget-v1")
        self.assertEqual(result["status"], "available")
        by_name = {unit["nav"]["name"]: unit for unit in result["units"]}
        self.assertIn("make_stable", by_name)
        self.assertTrue(by_name["make_stable"]["slices"])
        # slices live in a deduplicated pool, referenced by deterministic ids
        slice_id = by_name["make_stable"]["slices"][0]
        self.assertIn(slice_id, result["slices"])
        slice0 = result["slices"][slice_id]
        self.assertEqual(slice0["file"], "src/io.py")
        self.assertEqual(slice0["start_line"], 3)
        self.assertEqual(slice0["end_line"], 4)
        self.assertTrue(slice0["lines"])
        self.assertEqual(slice0["lines"][0]["text"], "def make_stable(x):")

    def test_light_navigation_fields_and_identity(self) -> None:
        result = self.assemble(budget_bytes=10_000)
        nav = result["units"][0]["nav"]
        for key in ("name", "kind", "file", "start_line", "end_line",
                    "symbol_id", "source", "rank", "entry_source"):
            self.assertIn(key, nav)
        self.assertEqual(nav["source"], "graph")
        self.assertEqual(nav["symbol_id"], "symbol:aa")

    def test_definition_flag_preserved(self) -> None:
        flags = {"symbol:aa": True, "symbol:bb": False}
        result = self.assemble(budget_bytes=10_000, definition_flags=flags)
        by_name = {unit["nav"]["name"]: unit for unit in result["units"]}
        self.assertIs(by_name["make_stable"]["nav"]["definition_flag"], True)
        self.assertIs(by_name["hub"]["nav"]["definition_flag"], False)

    def test_dedup_repeated_slices(self) -> None:
        # two candidates overlapping the same span: delivered once
        dup = [{"name": "make_stable", "kind": "Function", "file": "src/io.py",
                "start_line": 3, "end_line": 4, "symbol_id": "symbol:aa",
                "source": "graph", "rank": 1},
               {"name": "make_stable_dup", "kind": "Function", "file": "src/io.py",
                "start_line": 3, "end_line": 4, "symbol_id": "symbol:cc",
                "source": "graph", "rank": 2}]
        result = assemble_context(dup, 10_000, repo_root=self.root)
        # the shared span is delivered once in the pool, referenced by both
        self.assertEqual(len(result["slices"]), 1)
        for unit in result["units"]:
            self.assertTrue(unit["slices"])

    def test_primary_fact_protection(self) -> None:
        # A budget that fits only the primary unit (computed from the actual
        # minimal-state payload): secondary units are omitted whole, while the
        # primary navigation + slices stay intact.
        minimal = self.assemble(budget_bytes=0)
        tight = minimal["serialized_bytes"]
        result = self.assemble(budget_bytes=tight)
        names = [unit["nav"]["name"] for unit in result["units"]]
        self.assertEqual(names, ["make_stable"])
        self.assertTrue(result["units"][0]["slices"])
        self.assertTrue(result["slices"])
        reasons = {item["reason"] for item in result["omitted_by_budget"]}
        self.assertEqual(reasons, {"budget_unit"})

    def test_omitted_by_budget_entries_are_explicit(self) -> None:
        result = self.assemble(budget_bytes=700)
        self.assertTrue(result["omitted_by_budget"])
        for entry in result["omitted_by_budget"]:
            self.assertIn("identity", entry)
            self.assertIn("reason", entry)
            self.assertIn(entry["reason"], {"budget_unit", "budget_minimal_slice"})

    def test_continuation_traceable_and_content_free(self) -> None:
        result = self.assemble(budget_bytes=700)
        self.assertTrue(result["continuation"])
        for entry in result["continuation"]:
            self.assertIn("command", entry)
            self.assertIn("args", entry)
            self.assertIn(entry["command"], {"task-context", "retrieval"})
        # no source content is re-expanded inside continuation args
        serialized = serialize(result)
        self.assertNotIn("def hub(x):", serialized)
        self.assertNotIn("make the stable output buffer", serialized)

    def test_serialized_bytes_measured_on_payload(self) -> None:
        result = self.assemble(budget_bytes=10_000)
        payload = json.dumps(
            {key: value for key, value in result.items()
             if key not in ("serialized_bytes", "token_estimate")},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        self.assertEqual(result["serialized_bytes"],
                         len(payload.encode("utf-8")))

    def test_token_estimate_is_an_estimate_only(self) -> None:
        result = self.assemble(budget_bytes=10_000)
        estimate = result["token_estimate"]
        self.assertEqual(estimate["method"], "bytes/4")
        self.assertIn("estimated", estimate)
        self.assertIn("actual model tokens", estimate["note"])

    def test_tiny_budget_legal_structure(self) -> None:
        result = self.assemble(budget_bytes=120)
        self.assertEqual(result["status"], "budget_forced_minimal")
        # primary navigation (identity + position) always survives
        self.assertEqual(result["units"][0]["nav"]["name"], "make_stable")
        self.assertTrue(result["omitted_by_budget"])
        self.assertTrue(result["continuation"])
        # still a valid, parseable structure
        self.assertIn("schema", result)

    def test_no_reexpansion_of_omitted_content(self) -> None:
        result = self.assemble(budget_bytes=700)
        for slice_id, slice_item in result["slices"].items():
            for line in slice_item["lines"]:
                self.assertNotIn(line["text"],
                                 serialize(result["omitted_by_budget"]))
        self.assertNotIn("RETURN_ERROR = 3",
                         serialize(result["continuation"]))

    def test_repeated_calls_are_byte_identical(self) -> None:
        first = self.assemble(budget_bytes=700)
        second = self.assemble(budget_bytes=700)
        self.assertEqual(serialize(first), serialize(second))

    def test_invalid_budget_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.assemble(budget_bytes=-1)
        with self.assertRaises(ValueError):
            self.assemble(budget_bytes=1.5)

    def test_zero_budget_omits_everything_but_primary_nav(self) -> None:
        result = self.assemble(budget_bytes=0)
        self.assertEqual(result["status"], "budget_forced_minimal")
        self.assertEqual(result["units"][0]["nav"]["name"], "make_stable")
        self.assertGreaterEqual(len(result["omitted_by_budget"]), 2)

    def test_empty_candidates_status_empty(self) -> None:
        result = assemble_context([], 6000, repo_root=self.root)
        self.assertEqual(result["status"], "empty")
        self.assertEqual(result["units"], [])
        self.assertEqual(result["serialized_bytes"] > 0, True)

    def test_graphquery_integration_with_definition_flags(self) -> None:
        write(self.root / "src" / "impl.cpp",
              "int shared_impl(int x);\nint shared_impl(int x) { return x; }\n")
        database = Path(self.temp.name) / "graph.db"
        full_index(self.root, database)
        cands = [{"name": "shared_impl", "kind": "Function", "file": "src/impl.cpp",
                  "start_line": 2, "end_line": 2, "symbol_id": None,
                  "source": "graph", "rank": 1}]
        # resolve the real symbol id via the graph
        with GraphQuery(database) as query:
            definition = query.get_definition("shared_impl")
            data = definition["data"]
            cands[0]["symbol_id"] = data["id"]
            result = query.assemble_context(cands, 10_000)
        nav = result["units"][0]["nav"]
        self.assertIn("definition_flag", nav)
        self.assertIsInstance(nav["definition_flag"], bool)
        self.assertTrue(result["units"][0]["slices"])
        self.assertTrue(result["slices"])

    def test_cli_command(self) -> None:
        database = Path(self.temp.name) / "graph.db"
        full_index(self.root, database)
        candidates_file = Path(self.temp.name) / "cands.json"
        candidates_file.write_text(json.dumps({"candidates": candidates()}),
                                   encoding="utf-8")
        result = run(build_parser().parse_args(
            ["context-budget", "--candidates-file", str(candidates_file),
             "--budget", "700", "--database", str(database)]))
        self.assertEqual(result["status"], "budget_forced_minimal")
        self.assertEqual(result["units"][0]["nav"]["name"], "make_stable")
        self.assertTrue(result["omitted_by_budget"])

    def test_cli_not_built_state(self) -> None:
        candidates_file = Path(self.temp.name) / "cands.json"
        candidates_file.write_text(json.dumps({"candidates": candidates()}),
                                   encoding="utf-8")
        result = run(build_parser().parse_args(
            ["context-budget", "--candidates-file", str(candidates_file),
             "--database", str(Path(self.temp.name) / "missing.db")]))
        self.assertEqual(result["status"], "not_built")


if __name__ == "__main__":
    unittest.main()
