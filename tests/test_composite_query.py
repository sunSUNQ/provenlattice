"""PL-02 (#231): composite-query dual-mode contract tests.

Both modes deliver through PL-03 (``assemble_context``) using its additive
``final_view`` hook, so the byte budget, the ``serialized_bytes`` fixed point,
the minimum legal response, omission markers and the pagination cursor are all
measured on the final composite object actually emitted.  Symbol mode feeds the
resolved anchor symbol as the PL-03 primary candidate unit (source slices keep
original-file UTF-8 byte coordinates; the anchor file is read once), fetches
one-hop relations only when requested and skips source reads entirely when
``include_source=False``.  Task mode hands candidate retrieval to PL-01
(``retrieve``) and everything budget-related to PL-03.  The CLI emits canonical
compact JSON bytes plus one terminal newline; existing command outputs stay
unchanged.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from provenlattice import cli
from provenlattice.analysis import CAPABILITY_CONTRACT
from provenlattice.context_budget import canonical_bytes, canonical_serialize
from provenlattice.defect import QUERY_NAMES
from provenlattice.graph import StaleGraphError, full_index
from provenlattice.query import COMPOSITE_SCHEMA, GraphQuery
from provenlattice.retrieval import CANDIDATE_CAP
from provenlattice.resolver import CALL_KIND_VERSION

HUB_SRC = (
    "def hub_center(x):\n"
    "    return leaf_fn(x)\n\n"
    + "".join(f"def caller_{i:02d}(x):\n    return hub_center(x)\n\n" for i in range(6))
    + "def top_caller(x):\n    return caller_00(x)\n\n"
    + "def leaf_fn(x):\n    return x\n\n"
    + "def ref_user(x):\n    fn = leaf_fn\n    return fn(x)\n\n"
    + "def uses_ghost(x):\n    return ghost_fn(x) + phantom_fn(x)\n"
)

LONG_SRC = (
    "def long_fn(x):\n"
    + "".join(f"    value_{i} = x + {i}\n" for i in range(300))
    + "    return value_299\n"
)

SOURCES = {
    "src/hub.py": HUB_SRC,
    "src/long.py": LONG_SRC,
    "src/dup_a.py": "def shared_name(x):\n    return x\n",
    "src/dup_b.py": "def shared_name(x):\n    return x + 1\n",
    "src/items.py": "".join(
        f"def task_item_{i:02d}(x):\n    return x + {i}\n\n" for i in range(10)),
    "include/c_api.h": "int c_api(int x);\n",
    "src/c_impl.c": (
        '#include "c_api.h"\n'
        "int c_api(int x) {\n    return x + 1;\n}\n\n"
        "int c_user(void) {\n    return c_api(1);\n}\n"
    ),
    "src/c_one.c": "static int multi_def(int x) {\n    return x + 1;\n}\n",
    "src/c_two.c": "static int multi_def(int x) {\n    return x + 2;\n}\n",
}

# Byte-exact fixtures (written with write_bytes, never newline-translated):
# CRLF lines, a file without a trailing newline and a CRLF mixed file.
BYTE_SOURCES = {
    "src/boundary.py": b"# a\r\ndef boundary_fn(): return 2\r\n",
    "src/noeol.py": b"def noeol_fn(x):\n    return x + 2",
    "src/mixed.py": (
        b"# h\r\ndef mixed_fn(x):\r\n    return x + 1\r\n\r\n"
        b"def mixed_caller(x):\r\n    return mixed_fn(x)\r\n"),
}

BASE_PARSER_NAMES = {
    "analysis", "analyze", "callees", "callers", "concurrency-profile",
    "context-budget", "defect", "definition", "dependencies", "dependents",
    "document", "evidence", "execution", "explain-module", "explain-symbol",
    "explain_module", "explain_symbol", "explore", "find-related-code",
    "find-related-documents", "find_related_code", "find_related_documents",
    "implemented", "index", "java-semantic", "knowledge", "raw-references",
    "references", "requirements", "retrieval", "shard", "status", "subgraph",
    "symbol", "task-context", "trace-evidence", "trace_evidence", "update",
}

POSITIONAL = {
    "task-context": ("symbol",),
    "explain-symbol": ("anchor",),
    "callers": ("symbol",),
    "callees": ("symbol",),
    "references": ("symbol",),
    "definition": ("symbol",),
    "raw-references": ("raw_name",),
    "symbol": ("name",),
    "retrieval": ("task_text",),
}

COMPACT_RELATION_KEYS = {
    "symbol_id", "name", "qualified_name", "kind", "language", "file",
    "start_line", "end_line", "signature", "relation", "evidence_ids",
}

INTERNAL_RELATION_KEYS = ("repo_id", "shard_id", "file_id", "metadata",
                          "edge_metadata", "source_hash")


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def payload(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def canonical_size(value: dict) -> int:
    return len(canonical_serialize(value).encode("utf-8"))


def manual_spans(envelope: dict) -> list[dict]:
    return [{"slice_id": slice_id, **envelope["slices"][slice_id]}
            for slice_id in sorted(envelope["slices"])]


def anchor_candidate(engine: GraphQuery, name: str) -> dict:
    data = engine.get_definition(name)["data"]
    return {"name": data.get("name"), "kind": data.get("kind"),
            "file": engine._source_path(data), "start_line": data.get("start_line"),
            "end_line": data.get("end_line"), "symbol_id": data["id"],
            "source": "graph", "rank": 1, "entry_source": ["symbol"]}


def entry_argv(entry: dict) -> list[str]:
    """Translate a continuation entry into the real CLI argv it advertises."""
    command = entry["command"]
    args = entry["args"]
    positionals = POSITIONAL.get(command, ())
    argv = [command]
    for name in positionals:
        if name in args:
            argv.append(str(args[name]))
    for key, value in args.items():
        if key in positionals or value is False or value is None:
            continue
        flag = "--" + key.replace("_", "-")
        if value is True:
            argv.append(flag)
        else:
            argv.extend([flag, str(value)])
    return argv


class _Fixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temp.name) / "repo"
        for relative, text in SOURCES.items():
            write(cls.root / relative, text)
        for relative, data in BYTE_SOURCES.items():
            path = cls.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        cls.database = Path(cls.temp.name) / "graph.db"
        full_index(cls.root, cls.database)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.temp.cleanup()

    def query(self):
        return GraphQuery(self.database)

    def composite(self, query: str, **kwargs) -> dict:
        with self.query() as engine:
            return engine.composite_query(query, **kwargs)

    def run_entry(self, entry: dict) -> dict:
        argv = [*entry_argv(entry), "--database", str(self.database), "--json"]
        return cli.run(cli.build_parser().parse_args(argv))

    def assert_budget_invariants(self, result: dict, requested: int) -> None:
        """R1/R2: the byte budget is enforced on the final emitted object."""
        canonical = canonical_size(result)
        budget = result["budget"]
        self.assertEqual(result["serialized_bytes"], canonical)
        self.assertEqual(budget["serialized_bytes"], canonical)
        self.assertEqual(budget["requested_bytes"], requested)
        self.assertEqual(result["token_estimate"]["estimated"], round(canonical / 4))
        self.assertEqual(result["token_estimate"]["method"], "bytes/4")
        self.assertIsInstance(result["budget_status"], str)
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
            self.assertEqual(exception["reason"],
                             "requested_below_minimum_legal_response")
            self.assertEqual(exception["requested_bytes"], requested)
            self.assertEqual(exception["serialized_bytes"], canonical)
            self.assertGreater(exception["minimum_legal_bytes"], requested)
            self.assertEqual(budget["minimum_legal_bytes"],
                             exception["minimum_legal_bytes"])


class CompositeSymbolModeTests(_Fixture):
    def test_available_default_delivers_pl03_anchor_unit(self) -> None:
        with self.query() as engine:
            task_context = engine.task_context("hub_center")
            definition = engine.get_definition("hub_center")
            manual = engine.assemble_context(
                [anchor_candidate(engine, "hub_center")], 6000,
                primary_identities=(definition["data"]["id"],))
            result = engine.composite_query("hub_center", query_type="symbol")
        self.assertEqual(result["schema"], COMPOSITE_SCHEMA)
        self.assertEqual(result["query"], "hub_center")
        self.assertEqual(result["query_type"], "symbol")
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["budget_status"], "available")
        for key in ("target", "definition_flags", "source_spans", "candidates",
                    "ambiguous", "source", "truncation", "continuation", "budget",
                    "budget_status", "serialized_bytes", "token_estimate",
                    "omitted_by_budget", "callers", "callees", "references",
                    "caller_group"):
            self.assertIn(key, result, key)
        primary = task_context["primary_targets"][0]
        target = result["target"]
        self.assertEqual(target["symbol_id"], primary["symbol_id"])
        self.assertEqual(target["qualified_name"], primary["qualified_name"])
        self.assertEqual(target["file"], primary["file"])
        self.assertEqual(target["start_line"], primary["start_line"])
        self.assertEqual(target["end_line"], primary["end_line"])
        self.assertEqual(target["evidence_ids"], primary["evidence_ids"])
        data = definition["data"]
        self.assertEqual(target["symbol_id"], data["id"])
        self.assertEqual(target["name"], data["name"])
        self.assertEqual(target["kind"], data["kind"])
        self.assertEqual(target["signature"], data["signature"])
        self.assertIsNone(target["definition_flag"])  # Python: not inferred
        flags = result["definition_flags"]
        self.assertEqual(len(flags), 1)
        self.assertEqual(flags[0]["origin"], "target")
        self.assertEqual(flags[0]["source"], "definition")
        self.assertEqual(flags[0]["definition_flag"], None)
        self.assertEqual(flags[0]["symbol_id"], target["symbol_id"])
        self.assertEqual(flags[0]["evidence_ids"], target["evidence_ids"])
        # source spans and candidates are the PL-03 envelope slice / unit view
        self.assertTrue(result["source_spans"])
        self.assertEqual(result["source_spans"], manual_spans(manual))
        self.assertEqual(result["candidates"], manual["units"])
        self.assertEqual(len(result["candidates"]), 1)
        unit = result["candidates"][0]
        self.assertEqual(set(unit), {"nav", "slices", "slices_status"})
        self.assertEqual(unit["slices_status"], "included")
        self.assertEqual(unit["slices"],
                         [span["slice_id"] for span in result["source_spans"]])
        nav = unit["nav"]
        self.assertEqual(nav["symbol_id"], target["symbol_id"])
        self.assertEqual(nav["name"], target["name"])
        self.assertEqual(nav["kind"], target["kind"])
        self.assertEqual(nav["file"], target["file"])
        self.assertEqual((nav["start_line"], nav["end_line"]),
                         (target["start_line"], target["end_line"]))
        self.assertEqual(nav["source"], "graph")
        self.assertEqual(nav["rank"], 1)
        self.assertEqual(nav["entry_source"], ["symbol"])
        self.assertIsNone(nav["definition_flag"])
        span = result["source_spans"][0]
        self.assertEqual(set(span), {"slice_id", "file", "start_line", "end_line",
                                     "start_byte", "end_byte", "source", "lines"})
        self.assertTrue(span["slice_id"].startswith("slice:"))
        self.assertTrue(span["lines"])
        self.assertEqual([item["n"] for item in span["lines"]],
                         list(range(span["start_line"], span["end_line"] + 1)))
        self.assertEqual(result["ambiguous"], [])
        self.assertEqual(result["callers"], [])
        self.assertEqual(result["callees"], [])
        self.assertEqual(result["references"], [])
        self.assertIsNone(result["caller_group"])
        self.assertEqual(result["truncation"], {
            "truncated": False,
            "omitted_by_budget": {"returned": 0, "total": 0},
            "next_offset": None,
            "omitted_count": 0,
            "omitted_by_budget_count": 0,
            "omitted_slice_count": 0,
            "dedup_slice_count": 0,
            "omitted_relations": {"callers": 0, "callees": 0, "references": 0}})
        self.assertEqual(result["omitted_by_budget"], [])
        self.assert_budget_invariants(result, 6000)
        self.assertTrue(result["budget"]["budget_satisfied"])
        self.assertIsNone(result["budget"]["exception"])
        self.assertLessEqual(canonical_size(result), 6000)
        self.assertEqual(result["source"], {
            "mode": "symbol", "components": ["definition", "context-budget"],
            "sections": {
                "target": "definition", "definition_flags": "definition",
                "source_spans": "context-budget", "candidates": "context-budget",
                "ambiguous": "definition", "callers": None, "callees": None,
                "references": None, "truncation": "context-budget",
                "continuation": "composite-query"}})
        continuation = result["continuation"]
        self.assertIsNone(continuation["cursor"])
        self.assertIsNone(continuation["next_record_minimum_bytes"])
        self.assertEqual([entry["command"] for entry in continuation["entries"]],
                         ["task-context", "explain-symbol", "callers", "callees",
                          "references"])
        commands = [(entry["command"], payload(entry["args"]))
                    for entry in continuation["entries"]]
        self.assertEqual(len(commands), len(set(commands)))

    def test_include_source_false_keeps_location_and_flags(self) -> None:
        full = self.composite("hub_center", query_type="symbol")
        bare = self.composite("hub_center", query_type="symbol", include_source=False)
        self.assertEqual(bare["source_spans"], [])
        self.assertTrue(full["source_spans"])
        for key in ("target", "definition_flags", "ambiguous", "status",
                    "budget_status"):
            self.assertEqual(bare[key], full[key], key)
        self.assertEqual(bare["candidates"][0]["nav"], full["candidates"][0]["nav"])
        self.assertEqual(bare["candidates"][0]["slices"], [])
        self.assertEqual(bare["candidates"][0]["slices_status"], "unavailable")
        self.assertTrue(full["candidates"][0]["slices"])
        self.assertEqual(full["candidates"][0]["slices_status"], "included")
        self.assert_budget_invariants(full, 6000)
        self.assert_budget_invariants(bare, 6000)

    def test_one_hop_relations_are_compact_identity_evidence_projection(self) -> None:
        with self.query() as engine:
            callers = engine.get_callers("hub_center")
            callees = engine.get_callees("hub_center")
            references = engine.get_references("leaf_fn")
        result = self.composite("hub_center", query_type="symbol",
                                include_callers=True, include_callees=True)
        self.assertEqual(len(callers["data"]), 6)
        self.assertEqual(len(result["callers"]), 6)
        for item, row in zip(result["callers"], callers["data"]):
            self.assertEqual(set(item), COMPACT_RELATION_KEYS)
            self.assertEqual(item["symbol_id"], row["id"])
            for key in ("name", "qualified_name", "kind", "language",
                        "start_line", "end_line", "signature", "relation"):
                self.assertEqual(item[key], row[key], key)
            self.assertEqual(item["file"], "src/hub.py")
            self.assertEqual(item["relation"], "CALLS")
            expected = sorted({
                evidence["evidence_id"] for evidence in callers["evidence"]
                if row["id"] in (evidence.get("source_id"),
                                 evidence.get("target_id"))})
            self.assertEqual(item["evidence_ids"], expected)
            self.assertTrue(item["evidence_ids"])
            self.assertTrue(all(eid.startswith("E-")
                                for eid in item["evidence_ids"]))
            for internal in INTERNAL_RELATION_KEYS:
                self.assertNotIn(internal, item)
        self.assertEqual(len(result["callees"]), len(callees["data"]))
        for item, row in zip(result["callees"], callees["data"]):
            self.assertEqual(set(item), COMPACT_RELATION_KEYS)
            self.assertEqual(item["symbol_id"], row["id"])
            self.assertEqual(item["relation"], row["relation"])
            expected = sorted({
                evidence["evidence_id"] for evidence in callees["evidence"]
                if row["id"] in (evidence.get("source_id"),
                                 evidence.get("target_id"))})
            self.assertEqual(item["evidence_ids"], expected)
        # one hop only: top_caller calls caller_00, never hub_center directly
        names = {item["qualified_name"] for item in result["callers"]}
        self.assertEqual(names, {f"src.hub.caller_{i:02d}" for i in range(6)})
        self.assertNotIn("src.hub.top_caller", names)
        self.assertEqual({item["qualified_name"] for item in result["callees"]},
                         {"src.hub.leaf_fn"})
        self.assertEqual(result["references"], [])
        self.assertEqual(result["source"]["components"],
                         ["definition", "context-budget", "callers", "callees"])
        self.assertEqual(result["source"]["sections"]["callers"], "callers")
        self.assertEqual(result["source"]["sections"]["callees"], "callees")
        self.assertIsNone(result["source"]["sections"]["references"])
        self.assert_budget_invariants(result, 6000)
        refs = self.composite("leaf_fn", query_type="symbol", include_references=True)
        self.assertEqual(len(refs["references"]), len(references["data"]))
        ref_item, ref_row = refs["references"][0], references["data"][0]
        self.assertEqual(set(ref_item), COMPACT_RELATION_KEYS)
        self.assertEqual(ref_item["symbol_id"], ref_row["id"])
        self.assertEqual(ref_item["relation"], ref_row["relation"])
        expected = sorted({
            evidence["evidence_id"] for evidence in references["evidence"]
            if ref_row["id"] in (evidence.get("source_id"),
                                 evidence.get("target_id"))})
        self.assertEqual(ref_item["evidence_ids"], expected)
        self.assertEqual({item["qualified_name"] for item in refs["references"]},
                         {"src.hub.ref_user"})
        self.assertEqual(refs["callers"], [])
        self.assertEqual(refs["source"]["sections"]["references"], "references")
        self.assertIsNone(refs["source"]["sections"]["callers"])
        self.assertEqual(refs["source"]["components"],
                         ["definition", "context-budget", "references"])
        self.assert_budget_invariants(refs, 6000)

    def test_empty_relations_return_empty_lists_without_error(self) -> None:
        result = self.composite("ref_user", query_type="symbol",
                                include_callers=True, include_callees=True,
                                include_references=True)
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["callers"], [])
        self.assertEqual(result["callees"], [])
        self.assertEqual(result["references"], [])
        self.assert_budget_invariants(result, 6000)

    def test_relation_lists_bounded_by_candidate_limit_and_signalled(self) -> None:
        with self.query() as engine:
            callers = engine.get_callers("hub_center")["data"]
        result = self.composite("hub_center", query_type="symbol",
                                include_callers=True, candidate_limit=2)
        self.assertEqual(len(callers), 6)
        self.assertEqual([item["symbol_id"] for item in result["callers"]],
                         [row["id"] for row in callers[:2]])
        self.assertEqual(result["truncation"]["omitted_relations"],
                         {"callers": 4, "callees": 0, "references": 0})
        self.assertFalse(result["truncation"]["truncated"])
        default = self.composite("hub_center", query_type="symbol",
                                 include_callers=True)
        self.assertEqual(len(default["callers"]), 6)
        self.assertEqual(default["truncation"]["omitted_relations"],
                         {"callers": 0, "callees": 0, "references": 0})
        self.assertFalse(default["truncation"]["truncated"])
        wide = self.composite("hub_center", query_type="symbol",
                              include_callers=True, candidate_limit=20)
        self.assertEqual([item["symbol_id"] for item in wide["callers"]],
                         [row["id"] for row in callers])
        self.assertEqual(wide["truncation"]["omitted_relations"],
                         {"callers": 0, "callees": 0, "references": 0})
        # relations are bounded by the same candidate_limit budget input
        self.assertEqual(CANDIDATE_CAP, 15)

    def test_symbol_candidates_are_pl03_candidate_units(self) -> None:
        full = self.composite("uses_ghost", query_type="symbol")
        self.assertEqual(len(full["candidates"]), 1)
        unit = full["candidates"][0]
        self.assertEqual(set(unit), {"nav", "slices", "slices_status"})
        self.assertEqual(len(unit["slices"]), 1)
        self.assertEqual(unit["slices"],
                         [span["slice_id"] for span in full["source_spans"]])
        self.assertEqual(unit["slices_status"], "included")
        self.assertEqual(unit["nav"]["name"], "uses_ghost")
        self.assertEqual(unit["nav"]["symbol_id"], full["target"]["symbol_id"])
        self.assertEqual(unit["nav"]["file"], full["target"]["file"])
        self.assertEqual((unit["nav"]["start_line"], unit["nav"]["end_line"]),
                         (full["target"]["start_line"], full["target"]["end_line"]))
        limited = self.composite("uses_ghost", query_type="symbol",
                                 candidate_limit=1)
        self.assertEqual(payload(limited["candidates"]), payload(full["candidates"]))
        bare = self.composite("uses_ghost", query_type="symbol",
                              include_source=False)
        self.assertEqual(bare["candidates"][0]["slices"], [])
        self.assertEqual(bare["candidates"][0]["slices_status"], "unavailable")

    def test_c_family_definition_flags_and_caller_group(self) -> None:
        with self.query() as engine:
            definition = engine.get_definition("c_api")
            callers = engine.get_callers("c_api")
        result = self.composite("c_api", query_type="symbol", include_callers=True)
        self.assertEqual(result["status"], "available")  # decl + def is not ambiguous
        self.assertEqual(result["ambiguous"], [])
        self.assertTrue(result["target"]["definition_flag"])
        self.assertEqual(result["target"]["file"], "src/c_impl.c")
        flags = result["definition_flags"]
        self.assertEqual(len(flags), 2)
        self.assertEqual(flags[0]["origin"], "target")
        self.assertEqual(flags[0]["definition_flag"], True)
        self.assertEqual(flags[1]["origin"], "related_declaration")
        self.assertEqual(flags[1]["definition_flag"], False)
        self.assertEqual(flags[1]["file"], "include/c_api.h")
        self.assertEqual(flags[1]["symbol_id"],
                         definition["related_declarations"][0]["id"])
        self.assertEqual([item["symbol_id"] for item in result["callers"]],
                         [row["id"] for row in callers["data"]])
        self.assertEqual([item["name"] for item in result["callers"]],
                         [row["name"] for row in callers["data"]])
        self.assertEqual(result["caller_group"], callers["caller_group"])
        self.assert_budget_invariants(result, 6000)

    def test_c_two_definitions_are_ambiguous_not_silently_resolved(self) -> None:
        with self.query() as engine:
            definition = engine.get_definition("multi_def")
        self.assertTrue(definition.get("definition_ambiguous"))
        result = self.composite("multi_def", query_type="symbol")
        self.assertEqual(result["status"], "ambiguous")
        self.assertEqual(result["target"]["symbol_id"], definition["data"]["id"])
        expected = [(item["symbol_id"], item["kind"], item["qualified_name"])
                    for item in definition["definition_candidates"]]
        actual = [(item["symbol_id"], item["kind"], item["qualified_name"])
                  for item in result["ambiguous"]]
        self.assertEqual(actual, expected)
        self.assertEqual(len(actual), 2)
        for item in result["ambiguous"]:
            self.assertEqual(item["source"], "definition")
            self.assertEqual(item["status"], "ambiguous")
            self.assertEqual(item["definition_flag"], True)
            self.assertTrue(item["file"])
            self.assertTrue(item["evidence_ids"])

    def test_python_same_name_symbols_are_ambiguous(self) -> None:
        with self.query() as engine:
            definition = engine.get_definition("shared_name")
        result = self.composite("shared_name", query_type="symbol")
        self.assertEqual(result["status"], "ambiguous")
        self.assertEqual(result["budget_status"], "available")
        self.assertEqual(result["target"]["symbol_id"], definition["data"]["id"])
        names = [item["qualified_name"] for item in result["ambiguous"]]
        self.assertEqual(names, ["src.dup_a.shared_name", "src.dup_b.shared_name"])
        files = [item["file"] for item in result["ambiguous"]]
        self.assertEqual(files, ["src/dup_a.py", "src/dup_b.py"])
        for item in result["ambiguous"]:
            self.assertEqual(item["source"], "definition")
            self.assertIsNone(item["definition_flag"])  # never inferred

    def test_not_found_returns_navigation_suggestions(self) -> None:
        result = self.composite("no_such_symbol_xyz", query_type="symbol")
        self.assertEqual(result["status"], "not_found")
        self.assertEqual(result["budget_status"], "empty")
        self.assertIsNone(result["target"])
        for key in ("definition_flags", "source_spans", "candidates", "ambiguous",
                    "callers", "callees", "references", "omitted_by_budget"):
            self.assertEqual(result[key], [], key)
        entries = result["continuation"]["entries"]
        self.assertEqual([entry["command"] for entry in entries],
                         ["symbol", "retrieval", "raw-references"])
        for entry in entries:
            self.assertEqual(entry["status"], "available")
            self.assertIn("candidate_navigation", entry["reason"])
        self.assertFalse(result["truncation"]["truncated"])
        self.assertEqual(result["truncation"]["omitted_relations"],
                         {"callers": 0, "callees": 0, "references": 0})
        self.assertEqual(result["source"]["sections"]["target"], None)
        self.assertEqual(result["source"]["sections"]["source_spans"],
                         "context-budget")
        self.assertEqual(result["source"]["sections"]["candidates"],
                         "context-budget")
        self.assert_budget_invariants(result, 6000)
        self.assertTrue(result["budget"]["budget_satisfied"])

    def test_symbol_input_never_falls_back_to_task_retrieval(self) -> None:
        # A sentence is not guessed into a task query: symbol mode stays symbol mode.
        with mock.patch.object(GraphQuery, "retrieve",
                               side_effect=AssertionError("retrieve must not run")):
            result = self.composite("find the hub center implementation",
                                    query_type="symbol")
        self.assertEqual(result["status"], "not_found")

    def test_continuation_entries_are_executable_existing_commands(self) -> None:
        with self.query() as engine:
            result = engine.composite_query("hub_center", query_type="symbol")
            ghost = engine.composite_query("uses_ghost", query_type="symbol")
            missing = engine.composite_query("no_such_symbol_xyz", query_type="symbol")
            empty_task = engine.composite_query("zzz_nothing_matches_zzz",
                                                query_type="task")
        resolved = _subparser_choices(cli.build_parser())
        commands = [entry["command"] for entry in result["continuation"]["entries"]]
        self.assertEqual(commands, ["task-context", "explain-symbol", "callers",
                                    "callees", "references"])
        self.assertTrue(set(commands) <= resolved)
        for entry in result["continuation"]["entries"]:
            output = self.run_entry(entry)
            self.assertIsInstance(output, dict)
            self.assertNotEqual(output.get("status"), "error")
        ghost_commands = [entry["command"] for entry in
                          ghost["continuation"]["entries"]]
        self.assertEqual(ghost_commands, ["task-context", "explain-symbol",
                                          "callers", "callees", "references"])
        for entry in ghost["continuation"]["entries"]:
            self.assertNotEqual(entry["command"], "raw-references")
            self.assertIsInstance(self.run_entry(entry), dict)
        for entry in missing["continuation"]["entries"]:
            self.assertEqual(entry["command"] in {"symbol", "retrieval",
                                                  "raw-references"}, True)
            self.assertEqual(entry["reason"], "candidate_navigation")
            self.assertIsInstance(self.run_entry(entry), dict)
        task_commands = [entry["command"] for entry in
                         empty_task["continuation"]["entries"]]
        self.assertEqual(task_commands, ["symbol", "raw-references", "retrieval"])
        for entry in empty_task["continuation"]["entries"]:
            self.assertIsInstance(self.run_entry(entry), dict)

    def test_budget_forced_minimal_reports_omitted_slice_and_recovery_entry(self) -> None:
        full = self.composite("hub_center", query_type="symbol", context_budget=6000)
        self.assertTrue(full["source_spans"])
        minimum = full["budget"]["minimum_legal_bytes"]
        self.assertGreater(minimum, 0)
        result = self.composite("hub_center", query_type="symbol",
                                context_budget=minimum)
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["budget_status"], "budget_forced_minimal")
        self.assertTrue(result["budget"]["budget_satisfied"])
        self.assertEqual(canonical_size(result), minimum)
        self.assertLessEqual(canonical_size(result), minimum)
        self.assert_budget_invariants(result, minimum)
        self.assertEqual(result["source_spans"], [])
        self.assertEqual(result["candidates"][0]["slices"], [])
        self.assertEqual(result["candidates"][0]["slices_status"],
                         "omitted_by_budget")
        self.assertTrue(result["truncation"]["truncated"])
        self.assertGreaterEqual(result["truncation"]["omitted_slice_count"], 1)
        commands = [entry["command"] for entry in result["continuation"]["entries"]]
        self.assertEqual(commands, ["task-context", "explain-symbol", "callers",
                                    "callees", "references"])
        keys = [(entry["command"], payload(entry["args"]))
                for entry in result["continuation"]["entries"]]
        self.assertEqual(len(keys), len(set(keys)))
        for entry in result["continuation"]["entries"]:
            output = self.run_entry(entry)
            self.assertIsInstance(output, dict)
            self.assertNotEqual(output.get("status"), "error")

    def test_when_relations_included_continuation_does_not_repeat_them(self) -> None:
        result = self.composite("c_api", query_type="symbol",
                                include_callers=True, include_callees=True,
                                include_references=True)
        commands = [entry["command"] for entry in result["continuation"]["entries"]]
        self.assertEqual(commands, ["task-context", "explain-symbol"])

    def test_no_depth_parameter_exists_one_hop_only(self) -> None:
        signature = inspect.signature(GraphQuery.composite_query)
        self.assertNotIn("depth", signature.parameters)
        self.assertNotIn("max_hops", signature.parameters)
        self.assertNotIn("hops", signature.parameters)

    def test_deterministic_repeat_across_sessions(self) -> None:
        first = self.composite("hub_center", query_type="symbol",
                               include_callers=True, include_source=True)
        second = self.composite("hub_center", query_type="symbol",
                                include_callers=True, include_source=True)
        self.assertEqual(payload(first), payload(second))
        again = self.composite("multi_def", query_type="symbol")
        self.assertEqual(payload(again),
                         payload(self.composite("multi_def", query_type="symbol")))

    def test_composite_does_not_mutate_database(self) -> None:
        before = hashlib.sha256(self.database.read_bytes()).hexdigest()
        self.composite("hub_center", query_type="symbol", include_callers=True)
        self.composite("task_item_00 task_item_01", query_type="task")
        after = hashlib.sha256(self.database.read_bytes()).hexdigest()
        self.assertEqual(before, after)


def _subparser_choices(parser) -> set[str]:
    for action in parser._actions:
        if hasattr(action, "choices") and isinstance(action.choices, dict):
            return set(action.choices)
    return set()


class CompositeValidationTests(_Fixture):
    def test_query_type_is_required_and_validated(self) -> None:
        with self.query() as engine:
            with self.assertRaises(TypeError):
                engine.composite_query("hub_center")
            for bad in ("auto", "SYMBOL", "", None, 1):
                with self.assertRaises(ValueError):
                    engine.composite_query("hub_center", query_type=bad)
        with self.assertRaises(SystemExit):
            cli.build_parser().parse_args(["composite-query", "hub_center"])
        with self.assertRaises(SystemExit):
            cli.build_parser().parse_args(
                ["composite-query", "hub_center", "--query-type", "auto"])

    def test_intent_and_flags_are_validated(self) -> None:
        with self.query() as engine:
            for bad in ("locate", "context", "relations"):
                result = engine.composite_query("hub_center", query_type="symbol",
                                                intent=bad)
                self.assertEqual(result["intent"], bad)
            with self.assertRaises(ValueError):
                engine.composite_query("hub_center", query_type="symbol",
                                       intent="guess")
            with self.assertRaises(ValueError):
                engine.composite_query("hub_center", query_type="symbol",
                                       include_source="yes")
            with self.assertRaises(ValueError):
                engine.composite_query("hub_center", query_type="symbol",
                                       include_callers=1)
            with self.assertRaises(ValueError):
                engine.composite_query(123, query_type="symbol")

    def test_candidate_limit_and_budget_fail_fast(self) -> None:
        with self.query() as engine:
            for bad in (0, -1, True, "5", 1.5):
                with self.assertRaises(ValueError):
                    engine.composite_query("hub_center", query_type="symbol",
                                           candidate_limit=bad)
            for bad in (-1, True, "6000", 1.5):
                with self.assertRaises(ValueError):
                    engine.composite_query("hub_center", query_type="symbol",
                                           context_budget=bad)
                with self.assertRaises(ValueError):
                    engine.composite_query("hub_center", query_type="task",
                                           context_budget=bad)
            for bad in ("cursor", 3, []):
                with self.assertRaises(ValueError):
                    engine.composite_query("hub_center", query_type="task",
                                           continuation=bad)
            with self.assertRaises(ValueError):
                engine.composite_query("hub_center", query_type="symbol",
                                       continuation={"offset": 0})
        with self.assertRaises(SystemExit):
            cli.build_parser().parse_args(
                ["composite-query", "hub_center", "--query-type", "task",
                 "--context-budget", "-1"])
        with self.assertRaises(SystemExit):
            cli.build_parser().parse_args(
                ["composite-query", "hub_center", "--query-type", "task",
                 "--candidate-limit", "0"])
        with self.assertRaises(SystemExit):
            cli.build_parser().parse_args(
                ["composite-query", "hub_center", "--query-type", "task",
                 "--continuation", "not-json"])

    def test_invalid_cursor_is_rejected_by_pl03(self) -> None:
        with self.query() as engine:
            with self.assertRaises(ValueError):
                engine.composite_query("hub_center", query_type="task",
                                       continuation={"offset": 0,
                                                     "input_digest": "bogus"})


class CompositeTaskModeTests(_Fixture):
    TASK_TEXT = "task_item_03 task_item_07"

    def test_available_task_mode_delivers_pl01_candidates_through_pl03(self) -> None:
        with self.query() as engine:
            retrieval = engine.retrieve(self.TASK_TEXT, limit=15)
        result = self.composite(self.TASK_TEXT, query_type="task")
        self.assertEqual(result["schema"], COMPOSITE_SCHEMA)
        self.assertEqual(result["query_type"], "task")
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["budget_status"], "available")
        self.assertIsNone(result["target"])
        self.assertTrue(retrieval["candidates"])
        units = result["candidates"]
        self.assertTrue(units)
        ret_pairs = [(candidate.get("name"), candidate.get("symbol_id"))
                     for candidate in retrieval["candidates"]]
        position = 0
        for unit in units:
            nav = unit["nav"]
            pair = (nav.get("name"), nav.get("symbol_id"))
            while position < len(ret_pairs) and ret_pairs[position] != pair:
                position += 1
            self.assertLess(position, len(ret_pairs), pair)
            position += 1
        slice_ids = {span["slice_id"] for span in result["source_spans"]}
        for unit in units:
            nav = unit["nav"]
            self.assertTrue(nav["file"])
            self.assertIsNotNone(nav["start_line"])
            self.assertTrue(set(unit["slices"]) <= slice_ids)
            if unit["slices_status"] == "included":
                self.assertTrue(unit["slices"])
        self.assertEqual(result["source_spans"], sorted(
            result["source_spans"], key=lambda span: span["slice_id"]))
        for span in result["source_spans"]:
            self.assertEqual(subset_keys(span, {
                "slice_id", "file", "start_line", "end_line", "start_byte",
                "end_byte", "source", "lines"}), set())
            self.assertTrue(span["lines"])
        self.assertEqual(len(result["definition_flags"]), len(units))
        for unit, flag in zip(units, result["definition_flags"]):
            nav = unit["nav"]
            self.assertEqual(flag["definition_flag"], nav["definition_flag"])
            self.assertEqual(flag["symbol_id"], nav["symbol_id"])
            self.assertEqual(flag["name"], nav["name"])
            self.assertEqual(flag["kind"], nav["kind"])
            self.assertEqual(flag["file"], nav["file"])
            self.assertEqual(flag["start_line"], nav["start_line"])
            self.assertEqual(flag["end_line"], nav["end_line"])
            self.assertEqual(flag["source"], "context-budget")
        self.assertEqual(result["callers"], [])
        self.assertEqual(result["callees"], [])
        self.assertEqual(result["references"], [])
        self.assertIsNone(result["caller_group"])
        self.assertEqual(result["source"]["components"],
                         ["retrieval", "context-budget"])
        self.assertEqual(result["source"]["sections"]["candidates"],
                         "retrieval+context-budget")
        self.assertEqual(result["source"]["sections"]["source_spans"],
                         "context-budget")
        self.assertEqual(result["source"]["sections"]["ambiguous"], "retrieval")
        truncation = result["truncation"]
        self.assertEqual(set(truncation), {
            "truncated", "omitted_by_budget", "next_offset", "omitted_count",
            "omitted_by_budget_count", "omitted_slice_count",
            "dedup_slice_count"})
        self.assertEqual(truncation["omitted_by_budget"]["returned"],
                         len(result["omitted_by_budget"]))
        self.assertGreaterEqual(truncation["omitted_by_budget"]["total"],
                                truncation["omitted_by_budget"]["returned"])
        self.assertEqual(truncation["omitted_by_budget_count"], sum(
            1 for item in result["omitted_by_budget"]
            if item.get("reason") == "budget_unit"))
        self.assert_budget_invariants(result, 6000)
        self.assertTrue(result["budget"]["budget_satisfied"])
        self.assertLessEqual(canonical_size(result), 6000)
        self.assertTrue(result["source_spans"])

    def test_candidate_limit_is_handed_to_pl01(self) -> None:
        with self.query() as engine:
            retrieval = engine.retrieve(self.TASK_TEXT, limit=3)
        result = self.composite(self.TASK_TEXT, query_type="task", candidate_limit=3)
        self.assertLessEqual(len(retrieval["candidates"]), 3)
        allowed = {(candidate.get("name"), candidate.get("symbol_id"))
                   for candidate in retrieval["candidates"]}
        self.assertTrue(result["candidates"])
        for unit in result["candidates"]:
            nav = unit["nav"]
            self.assertIn((nav.get("name"), nav.get("symbol_id")), allowed)
        slice_ids = {span["slice_id"] for span in result["source_spans"]}
        for unit in result["candidates"]:
            self.assertTrue(set(unit["slices"]) <= slice_ids)

    def test_budget_is_enforced_on_final_composite_object(self) -> None:
        budgets = (0, 600, 1200, 1500, 1796, 2000, 2300, 2600, 2800, 3000, 4000,
                   6000)
        for query_text in (self.TASK_TEXT, "task_item"):
            sizes = {}
            for budget in budgets:
                result = self.composite(query_text, query_type="task",
                                        context_budget=budget)
                self.assertEqual(result["budget"]["requested_bytes"], budget)
                self.assert_budget_invariants(result, budget)
                sizes[budget] = canonical_size(result)
            self.assertLess(sizes[0], sizes[6000])
            final = self.composite(query_text, query_type="task",
                                   context_budget=6000)
            self.assertEqual(final["status"], "available")
            self.assertTrue(final["budget"]["budget_satisfied"])
            self.assertIsNone(final["budget"]["exception"])
            self.assertLessEqual(canonical_size(final), 6000)
            included = [unit for unit in final["candidates"]
                        if unit["slices_status"] == "included"]
            if included:
                self.assertTrue(final["source_spans"])
        text_final = self.composite(self.TASK_TEXT, query_type="task",
                                    context_budget=6000)
        self.assertTrue(text_final["source_spans"])
        tiny = self.composite(self.TASK_TEXT, query_type="task", context_budget=300)
        self.assertEqual(tiny["status"], "budget_insufficient")
        self.assertEqual(tiny["budget_status"], "budget_insufficient")
        self.assertFalse(tiny["budget"]["budget_satisfied"])
        self.assertEqual(tiny["budget"]["exception"]["reason"],
                         "requested_below_minimum_legal_response")
        self.assertEqual(canonical_size(tiny),
                         tiny["budget"]["exception"]["serialized_bytes"])

    def test_next_record_minimum_bytes_is_obtainable(self) -> None:
        initial = self.composite(self.TASK_TEXT, query_type="task",
                                 context_budget=600)
        self.assertEqual(initial["status"], "budget_insufficient")
        minimum = initial["continuation"]["next_record_minimum_bytes"]
        self.assertIsInstance(minimum, int)
        self.assertGreater(minimum, 600)
        reissue = self.composite(self.TASK_TEXT, query_type="task",
                                 context_budget=minimum)
        self.assertNotEqual(reissue["status"], "budget_insufficient")
        self.assertTrue(reissue["budget"]["budget_satisfied"])
        self.assertLessEqual(canonical_size(reissue), minimum)
        self.assertTrue(reissue["candidates"] or reissue["omitted_by_budget"])
        self.assert_budget_invariants(reissue, minimum)

    def test_pagination_cursor_resumes_through_continuation_input(self) -> None:
        chosen = None
        for budget in range(2500, 3000, 10):
            probe = self.composite(self.TASK_TEXT, query_type="task",
                                   context_budget=budget)
            if probe["continuation"]["cursor"] and probe["omitted_by_budget"]:
                chosen = (budget, probe)
                break
        self.assertIsNotNone(chosen, "fixture must yield a paginated omitted page")
        budget, page1 = chosen
        cursor = page1["continuation"]["cursor"]
        self.assertIsNotNone(cursor)
        self.assertEqual(page1["truncation"]["next_offset"], cursor["offset"])
        self.assert_budget_invariants(page1, budget)
        page2 = self.composite(self.TASK_TEXT, query_type="task",
                               context_budget=budget, continuation=cursor)
        self.assertEqual(page2["budget"]["requested_bytes"], budget)
        self.assert_budget_invariants(page2, budget)
        self.assertTrue(page2["candidates"])
        self.assertNotEqual(payload(page1["omitted_by_budget"]),
                            payload(page2["omitted_by_budget"]))
        self.assertNotEqual(page2["continuation"]["cursor"], cursor)
        # budget change invalidates the previous cursor (digest binds budget)
        with self.assertRaises(ValueError):
            self.composite(self.TASK_TEXT, query_type="task",
                           context_budget=budget + 50, continuation=cursor)

    def test_include_source_false_delivers_navigation_only(self) -> None:
        result = self.composite(self.TASK_TEXT, query_type="task",
                                include_source=False)
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["source_spans"], [])
        self.assertTrue(result["candidates"])
        for unit in result["candidates"]:
            self.assertEqual(unit["slices"], [])
            self.assertEqual(unit["slices_status"], "unavailable")
            self.assertTrue(unit["nav"]["file"])
            self.assertIsNotNone(unit["nav"]["start_line"])
        self.assertEqual(result["budget_status"], "available")
        self.assertTrue(result["budget"]["budget_satisfied"])
        self.assert_budget_invariants(result, 6000)
        with_source = self.composite(self.TASK_TEXT, query_type="task")
        self.assertTrue(with_source["source_spans"])

    def test_empty_task_returns_suggestions_and_legal_structure(self) -> None:
        result = self.composite("zzz_nothing_matches_zzz", query_type="task")
        self.assertEqual(result["status"], "empty")
        self.assertEqual(result["candidates"], [])
        self.assertEqual(result["source_spans"], [])
        self.assertEqual(result["definition_flags"], [])
        self.assertIsNone(result["target"])
        self.assertEqual(result["budget_status"], "empty")
        self.assertTrue(result["budget"]["budget_satisfied"])
        self.assertFalse(result["truncation"]["truncated"])
        self.assertEqual(result["truncation"]["omitted_by_budget"],
                         {"returned": 0, "total": 0})
        self.assertEqual(result["continuation"]["cursor"], None)
        self.assertEqual(result["continuation"]["next_record_minimum_bytes"], None)
        self.assert_budget_invariants(result, 6000)
        commands = [entry["command"] for entry in result["continuation"]["entries"]]
        self.assertEqual(commands, ["symbol", "raw-references", "retrieval"])
        for entry in result["continuation"]["entries"]:
            self.assertEqual(entry["reason"], "candidate_navigation")
            self.assertIsInstance(self.run_entry(entry), dict)

    def test_task_continuation_entries_are_executable(self) -> None:
        result = self.composite(self.TASK_TEXT, query_type="task")
        symbols = [unit["nav"]["symbol_id"] for unit in result["candidates"]
                   if unit["nav"].get("symbol_id")]
        self.assertTrue(symbols)
        entries = result["continuation"]["entries"]
        commands = [entry["command"] for entry in entries]
        self.assertIn("task-context", commands)
        self.assertIn("explain-symbol", commands)
        keys = [(entry["command"], payload(entry["args"])) for entry in entries]
        self.assertEqual(len(keys), len(set(keys)))
        for entry in entries:
            output = self.run_entry(entry)
            self.assertIsInstance(output, dict)
            self.assertNotEqual(output.get("status"), "error")

    def test_task_ambiguity_is_surfaced_from_retrieval(self) -> None:
        with self.query() as engine:
            retrieval = engine.retrieve("multi_def", limit=15)
        self.assertTrue(retrieval["ambiguity"])
        result = self.composite("multi_def", query_type="task")
        self.assertEqual(result["status"], retrieval["status"])
        expected = []
        for group in retrieval["ambiguity"]:
            for candidate in group["candidates"]:
                expected.append((group["name"], candidate["symbol_id"],
                                 candidate["qualified_name"]))
        actual = [(item["name"], item["symbol_id"], item["qualified_name"])
                  for item in result["ambiguous"]]
        self.assertEqual(actual, expected)
        self.assertTrue(actual)
        for item in result["ambiguous"]:
            self.assertEqual(item["source"], "retrieval")
            self.assertEqual(item["status"], "ambiguous")

    def test_task_relation_flags_are_not_applicable_and_return_empty_lists(self) -> None:
        result = self.composite(self.TASK_TEXT, query_type="task",
                                include_callers=True, include_callees=True,
                                include_references=True)
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["callers"], [])
        self.assertEqual(result["callees"], [])
        self.assertEqual(result["references"], [])
        self.assertIsNone(result["source"]["sections"]["callers"])
        self.assertIsNone(result["source"]["sections"]["callees"])
        self.assertIsNone(result["source"]["sections"]["references"])

    def test_task_mode_deterministic_and_db_untouched(self) -> None:
        before = hashlib.sha256(self.database.read_bytes()).hexdigest()
        first = self.composite(self.TASK_TEXT, query_type="task",
                               context_budget=1500)
        second = self.composite(self.TASK_TEXT, query_type="task",
                                context_budget=1500)
        self.assertEqual(payload(first), payload(second))
        after = hashlib.sha256(self.database.read_bytes()).hexdigest()
        self.assertEqual(before, after)


def subset_keys(mapping: dict, expected: set) -> dict:
    """Return expected keys missing from mapping (empty when all present)."""
    return expected - set(mapping)


class CompositeFinalObjectBudgetTests(_Fixture):
    def test_symbol_mode_enforces_explicit_budget_and_zero_is_insufficient(self) -> None:
        budgets = (0, 1, 500, 1000, 2000, 3000, 4000, 6000, 10000)
        for name in ("hub_center", "long_fn"):
            for budget in budgets:
                result = self.composite(name, query_type="symbol",
                                        context_budget=budget)
                self.assertEqual(result["budget"]["requested_bytes"], budget)
                self.assert_budget_invariants(result, budget)
                if budget == 0:
                    self.assertEqual(result["status"], "budget_insufficient")
                    self.assertEqual(result["budget_status"], "budget_insufficient")
                    self.assertFalse(result["budget"]["budget_satisfied"])
                    self.assertEqual(
                        result["budget"]["exception"]["reason"],
                        "requested_below_minimum_legal_response")
                    self.assertIsNotNone(result["target"])
                if budget == 6000:
                    self.assertEqual(result["status"], "available")
                    self.assertTrue(result["budget"]["budget_satisfied"])
                    self.assertLessEqual(canonical_size(result), 6000)
                    self.assertTrue(result["source_spans"])
        tiny = self.composite("hub_center", query_type="symbol", context_budget=0)
        full = self.composite("hub_center", query_type="symbol", context_budget=6000)
        self.assertNotEqual(payload(tiny), payload(full))
        self.assertLess(canonical_size(tiny), canonical_size(full))

    def test_not_found_and_empty_respect_zero_budget(self) -> None:
        missing = self.composite("no_such_symbol_xyz", query_type="symbol",
                                 context_budget=0)
        self.assertEqual(missing["status"], "budget_insufficient")
        self.assertEqual(missing["budget_status"], "budget_insufficient")
        self.assert_budget_invariants(missing, 0)
        empty = self.composite("zzz_nothing_matches_zzz", query_type="task",
                               context_budget=0)
        self.assertEqual(empty["status"], "budget_insufficient")
        self.assertEqual(empty["budget_status"], "budget_insufficient")
        self.assert_budget_invariants(empty, 0)

    def test_pl03_final_view_is_additive_and_validated(self) -> None:
        with self.query() as engine:
            candidates = [anchor_candidate(engine, "hub_center")]
            plain = engine.assemble_context(candidates, 6000)
            identity = engine.assemble_context(candidates, 6000,
                                               final_view=lambda envelope: envelope)
            self.assertEqual(payload(plain), payload(identity))
            with self.assertRaises(ValueError):
                engine.assemble_context(candidates, 6000, final_view="not-callable")


class CompositeByteCoordinateTests(_Fixture):
    def assert_original_file_coordinates(self, spans: list[dict]) -> None:
        cache: dict[str, tuple] = {}
        for span in spans:
            relative = span["file"]
            if relative not in cache:
                raw = (self.root / relative).read_bytes()
                parts = raw.split(b"\n")
                if parts and parts[-1] == b"":
                    parts.pop()
                starts, ends, texts = [], [], []
                offset = 0
                for part in parts:
                    content = part[:-1] if part.endswith(b"\r") else part
                    starts.append(offset)
                    ends.append(offset + len(content))
                    texts.append(content.decode("utf-8", "replace"))
                    offset += len(part) + 1
                cache[relative] = (starts, ends, texts)
            starts, ends, texts = cache[relative]
            self.assertEqual(span["start_byte"], starts[span["start_line"] - 1])
            self.assertEqual(span["end_byte"], ends[span["end_line"] - 1])
            self.assertEqual([item["text"] for item in span["lines"]],
                             texts[span["start_line"] - 1:span["end_line"]])

    def test_symbol_mode_slices_use_original_file_byte_coordinates(self) -> None:
        with self.query() as engine:
            definition = engine.get_definition("boundary_fn")
            manual = engine.assemble_context(
                [anchor_candidate(engine, "boundary_fn")], 6000,
                primary_identities=(definition["data"]["id"],))
            result = engine.composite_query("boundary_fn", query_type="symbol",
                                            context_budget=6000)
            v0 = engine.task_context("boundary_fn")
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["source_spans"], manual_spans(manual))
        self.assert_original_file_coordinates(result["source_spans"])
        span = result["source_spans"][0]
        raw = BYTE_SOURCES["src/boundary.py"]
        start = raw.index(b"def boundary_fn")
        end = raw.index(b"\r\n", start)
        self.assertEqual((span["start_line"], span["end_line"]), (2, 2))
        self.assertEqual((span["start_byte"], span["end_byte"]), (start, end))
        self.assertEqual((start, end, len(raw)), (5, 32, 34))
        self.assertEqual(span["lines"],
                         [{"n": 2, "text": "def boundary_fn(): return 2"}])
        # task-context V0 keeps its historical splitlines (newline-normalized)
        # offsets; the composite symbol mode never reuses that computation.
        v0_span = v0["source_spans"][0]
        self.assertEqual((v0_span["start_line"], v0_span["end_line"]), (2, 2))
        self.assertEqual(v0_span["start_byte"], 4)
        self.assertEqual(v0_span["end_byte"], 31)
        self.assertEqual(v0_span["start_byte"], len(b"# a\n"))
        self.assertNotEqual(v0_span["start_byte"], span["start_byte"])

    def test_no_trailing_newline_file_slice_matches_pl03_coordinates(self) -> None:
        with self.query() as engine:
            definition = engine.get_definition("noeol_fn")
            manual = engine.assemble_context(
                [anchor_candidate(engine, "noeol_fn")], 6000,
                primary_identities=(definition["data"]["id"],))
            result = engine.composite_query("noeol_fn", query_type="symbol",
                                            context_budget=6000)
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["source_spans"], manual_spans(manual))
        self.assert_original_file_coordinates(result["source_spans"])
        span = result["source_spans"][0]
        raw = BYTE_SOURCES["src/noeol.py"]
        self.assertEqual((span["start_line"], span["end_line"]), (1, 2))
        self.assertEqual((span["start_byte"], span["end_byte"]), (0, len(raw)))
        self.assertEqual(len(raw), 33)

    def test_crlf_mixed_symbol_and_task_slices_keep_original_byte_coordinates(self) -> None:
        with self.query() as engine:
            definition = engine.get_definition("mixed_fn")
            manual = engine.assemble_context(
                [anchor_candidate(engine, "mixed_fn")], 6000,
                primary_identities=(definition["data"]["id"],))
            symbol = engine.composite_query("mixed_fn", query_type="symbol",
                                            context_budget=6000)
            task = engine.composite_query("mixed_fn", query_type="task",
                                          context_budget=6000)
        self.assertEqual(symbol["source_spans"], manual_spans(manual))
        self.assert_original_file_coordinates(symbol["source_spans"])
        raw = BYTE_SOURCES["src/mixed.py"]
        span = symbol["source_spans"][0]
        self.assertEqual(
            (span["start_line"], span["end_line"], span["start_byte"],
             span["end_byte"]),
            (2, 3, raw.index(b"def mixed_fn"), raw.index(b"\r\n\r\n")))
        self.assertEqual((span["start_byte"], span["end_byte"]), (5, 39))
        self.assert_original_file_coordinates(task["source_spans"])
        task_files = {item["file"] for item in task["source_spans"]}
        self.assertIn("src/mixed.py", task_files)
        self.assertIn("src/boundary.py", task_files)
        for item in task["source_spans"]:
            if item["file"] == "src/mixed.py" and item["start_line"] == 1:
                self.assertEqual((item["start_byte"], item["end_byte"]), (0, 87))


class CompositeQueryCountTests(_Fixture):
    COUNTERS = ("_resolve_candidates", "get_definition", "task_context",
                "get_callers", "get_callees", "get_references",
                "get_raw_references", "retrieve", "assemble_context")

    class CountingQuery(GraphQuery):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.calls = {name: 0 for name in CompositeQueryCountTests.COUNTERS}

        def _resolve_candidates(self, symbol):
            self.calls["_resolve_candidates"] += 1
            return super()._resolve_candidates(symbol)

        def get_definition(self, symbol):
            self.calls["get_definition"] += 1
            return super().get_definition(symbol)

        def task_context(self, symbol):
            self.calls["task_context"] += 1
            return super().task_context(symbol)

        def get_callers(self, symbol, **kwargs):
            self.calls["get_callers"] += 1
            return super().get_callers(symbol, **kwargs)

        def get_callees(self, symbol):
            self.calls["get_callees"] += 1
            return super().get_callees(symbol)

        def get_references(self, symbol):
            self.calls["get_references"] += 1
            return super().get_references(symbol)

        def get_raw_references(self, **kwargs):
            self.calls["get_raw_references"] += 1
            return super().get_raw_references(**kwargs)

        def retrieve(self, *args, **kwargs):
            self.calls["retrieve"] += 1
            return super().retrieve(*args, **kwargs)

        def assemble_context(self, *args, **kwargs):
            self.calls["assemble_context"] += 1
            return super().assemble_context(*args, **kwargs)

    def test_symbol_mode_default_issues_only_definition_and_one_assembly(self) -> None:
        with self.CountingQuery(self.database) as query:
            query.composite_query("hub_center", query_type="symbol")
            calls = dict(query.calls)
        self.assertEqual(calls["_resolve_candidates"], 1)
        self.assertEqual(calls["assemble_context"], 1)
        for key in ("get_definition", "task_context", "get_callers",
                    "get_callees", "get_references", "get_raw_references",
                    "retrieve"):
            self.assertEqual(calls[key], 0, key)
        with self.CountingQuery(self.database) as query:
            query.composite_query("no_such_symbol_xyz", query_type="symbol")
            missing = dict(query.calls)
        self.assertEqual(missing["_resolve_candidates"], 1)
        self.assertEqual(missing["assemble_context"], 1)
        self.assertEqual(missing["retrieve"], 0)

    def test_symbol_mode_relations_are_fetched_only_when_requested(self) -> None:
        with self.CountingQuery(self.database) as query:
            query.composite_query("hub_center", query_type="symbol",
                                  include_callers=True, include_callees=True,
                                  include_references=True, candidate_limit=2)
            calls = dict(query.calls)
        self.assertEqual(calls["get_callers"], 1)
        self.assertEqual(calls["get_callees"], 1)
        self.assertEqual(calls["get_references"], 1)
        self.assertEqual(calls["get_raw_references"], 0)
        self.assertEqual(calls["retrieve"], 0)
        self.assertEqual(calls["assemble_context"], 1)
        with self.CountingQuery(self.database) as query:
            query.composite_query("hub_center", query_type="symbol",
                                  include_source=False)
            bare = dict(query.calls)
        self.assertEqual(bare["get_callers"], 0)
        self.assertEqual(bare["get_callees"], 0)
        self.assertEqual(bare["get_references"], 0)
        self.assertEqual(bare["get_raw_references"], 0)
        self.assertEqual(bare["assemble_context"], 1)

    def test_symbol_mode_reads_anchor_source_once_and_skips_without_source(self) -> None:
        real_read_text = Path.read_text
        real_read_bytes = Path.read_bytes
        counts = {"text": 0, "bytes": 0}

        def counting_read_text(path_self, *args, **kwargs):
            counts["text"] += 1
            return real_read_text(path_self, *args, **kwargs)

        def counting_read_bytes(path_self, *args, **kwargs):
            counts["bytes"] += 1
            return real_read_bytes(path_self, *args, **kwargs)

        with mock.patch.object(Path, "read_text", counting_read_text), \
                mock.patch.object(Path, "read_bytes", counting_read_bytes):
            with self.query() as query:
                query.composite_query("hub_center", query_type="symbol")
            default = dict(counts)
            counts.update(text=0, bytes=0)
            with self.query() as query:
                query.composite_query("hub_center", query_type="symbol",
                                      include_source=False)
            bare = dict(counts)
            counts.update(text=0, bytes=0)
            with self.query() as query:
                query.composite_query("hub_center", query_type="symbol",
                                      include_callers=True,
                                      include_callees=True,
                                      include_references=True)
            relations = dict(counts)
            counts.update(text=0, bytes=0)
            with self.query() as query:
                query.composite_query("task_item_03 task_item_07",
                                      query_type="task", include_source=False)
            task_bare = dict(counts)
            counts.update(text=0, bytes=0)
            with self.query() as query:
                query.composite_query("task_item_03 task_item_07",
                                      query_type="task")
            task_full = dict(counts)
        self.assertEqual(default, {"text": 0, "bytes": 1})
        self.assertEqual(bare, {"text": 0, "bytes": 0})
        self.assertEqual(relations, {"text": 0, "bytes": 1})
        self.assertEqual(task_bare["bytes"], 0)
        self.assertEqual(task_bare["text"], task_full["text"])
        with self.query() as engine:
            retrieval = engine.retrieve("task_item_03 task_item_07", limit=15)
        distinct_files = {candidate.get("file") for candidate in
                          retrieval["candidates"] if candidate.get("file")}
        self.assertEqual(task_full["bytes"], len(distinct_files))

    def test_task_mode_queries_pl01_once_and_pl03_once(self) -> None:
        with self.CountingQuery(self.database) as query:
            query.retrieve("task_item_03 task_item_07", limit=15)
            baseline = dict(query.calls)
        with self.CountingQuery(self.database) as query:
            query.composite_query("task_item_03 task_item_07", query_type="task",
                                  context_budget=1500)
            calls = dict(query.calls)
        self.assertEqual(baseline["retrieve"], 1)
        self.assertEqual(calls["retrieve"], 1)
        self.assertEqual(calls["assemble_context"], 1)
        for key in baseline:
            if key == "assemble_context":
                continue
            self.assertEqual(calls[key], baseline[key], key)
        for key in ("task_context", "get_callers", "get_callees",
                    "get_references"):
            self.assertEqual(calls[key], 0, key)


class CompositeCliTests(_Fixture):
    def cli(self, *args: str, database: Path | None = None) -> dict:
        argv = ["composite-query", *args, "--database",
                str(database or self.database), "--json"]
        return cli.run(cli.build_parser().parse_args(argv))

    def run_process(self, argv: list[str]) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "src")
        env["PYTHONIOENCODING"] = "utf-8"
        return subprocess.run(
            [sys.executable, "-m", "provenlattice.cli", *argv],
            capture_output=True, env=env, timeout=120)

    def test_cli_matches_python_api_for_both_modes(self) -> None:
        expected = self.composite("hub_center", query_type="symbol",
                                  include_callers=True)
        actual = self.cli("hub_center", "--query-type", "symbol",
                          "--include-callers")
        self.assertEqual(payload(actual), payload(expected))
        expected_task = self.composite("task_item_03 task_item_07", query_type="task",
                                       context_budget=1500, candidate_limit=5)
        actual_task = self.cli("task_item_03 task_item_07", "--query-type", "task",
                               "--context-budget", "1500", "--candidate-limit", "5")
        self.assertEqual(payload(actual_task), payload(expected_task))

    def test_cli_include_source_false_value(self) -> None:
        result = self.cli("hub_center", "--query-type", "symbol",
                          "--include-source", "false")
        self.assertEqual(result["source_spans"], [])
        default = self.cli("hub_center", "--query-type", "symbol")
        self.assertTrue(default["source_spans"])

    def test_cli_continuation_cursor_roundtrip(self) -> None:
        budget = None
        first = None
        for candidate_budget in range(2500, 3000, 10):
            probe = self.composite("task_item_03 task_item_07", query_type="task",
                                   context_budget=candidate_budget)
            if probe["continuation"]["cursor"] and probe["omitted_by_budget"]:
                budget, first = candidate_budget, probe
                break
        self.assertIsNotNone(budget)
        page1 = self.cli("task_item_03 task_item_07", "--query-type", "task",
                         "--context-budget", str(budget))
        self.assertEqual(payload(page1), payload(first))
        cursor = page1["continuation"]["cursor"]
        self.assertIsNotNone(cursor)
        page2 = self.cli("task_item_03 task_item_07", "--query-type", "task",
                         "--context-budget", str(budget),
                         "--continuation", json.dumps(cursor))
        expected = self.composite("task_item_03 task_item_07", query_type="task",
                                  context_budget=budget, continuation=cursor)
        self.assertEqual(payload(page2), payload(expected))
        self.assertNotEqual(payload(page2["omitted_by_budget"]),
                            payload(page1["omitted_by_budget"]))

    def test_cli_stdout_is_canonical_compact_json_plus_newline(self) -> None:
        cases = (
            (["hub_center", "--query-type", "symbol", "--include-callers"],
             {"query_type": "symbol", "include_callers": True}),
            (["task_item_03 task_item_07", "--query-type", "task",
              "--context-budget", "2650"],
             {"query_type": "task", "context_budget": 2650}),
            (["hub_center", "--query-type", "symbol", "--context-budget", "0"],
             {"query_type": "symbol", "context_budget": 0}),
        )
        for argv_args, kwargs in cases:
            completed = self.run_process(
                ["composite-query", *argv_args, "--database", str(self.database),
                 "--json"])
            self.assertEqual(completed.returncode, 0,
                             completed.stderr.decode("utf-8", "replace"))
            expected = self.composite(argv_args[0], **kwargs)
            want = (canonical_serialize(expected) + "\n").encode("utf-8")
            self.assertEqual(completed.stdout, want)
            self.assertEqual(completed.stdout.count(b"\n"), 1)
            self.assertTrue(completed.stdout.endswith(b"\n"))
            self.assertNotIn(b'\n  "', completed.stdout)
            self.assertEqual(json.loads(completed.stdout.decode("utf-8")),
                             expected)

    def test_context_budget_cli_stdout_is_canonical_too(self) -> None:
        with self.query() as engine:
            retrieval = engine.retrieve("hub_center", limit=15)
        candidates_file = Path(self.temp.name) / "candidates.json"
        candidates_file.write_text(json.dumps({"candidates": retrieval["candidates"]}),
                                   encoding="utf-8")
        argv = ["context-budget", "--candidates-file", str(candidates_file),
                "--budget", "2000", "--database", str(self.database), "--json"]
        completed = self.run_process(argv)
        self.assertEqual(completed.returncode, 0,
                         completed.stderr.decode("utf-8", "replace"))
        expected = cli.run(cli.build_parser().parse_args(argv))
        want = (canonical_serialize(expected) + "\n").encode("utf-8")
        self.assertEqual(completed.stdout, want)
        self.assertEqual(completed.stdout.count(b"\n"), 1)

    def test_cli_not_built_corrupt_stale_error_statuses(self) -> None:
        missing = self.cli("hub_center", "--query-type", "symbol",
                           database=Path(self.temp.name) / "none.db")
        self.assertEqual(missing["status"], "not_built")
        self.assertEqual(missing["schema"], COMPOSITE_SCHEMA)
        corrupt_path = Path(self.temp.name) / "corrupt.db"
        corrupt_path.write_text("not sqlite", encoding="utf-8")
        corrupt = self.cli("hub_center", "--query-type", "symbol",
                           database=corrupt_path)
        self.assertEqual(corrupt["status"], "corrupt")
        stale_path = Path(self.temp.name) / "stale.db"
        full_index(self.root, stale_path)
        with closing(sqlite3.connect(stale_path)) as connection:
            rows = connection.execute(
                "SELECT id, metadata FROM nodes WHERE kind='File'").fetchall()
            for node_id, metadata in rows:
                parsed = json.loads(metadata)
                parsed.setdefault("parsed", {})["call_kind_version"] = (
                    CALL_KIND_VERSION - 1)
                connection.execute("UPDATE nodes SET metadata=? WHERE id=?",
                                   (json.dumps(parsed, sort_keys=True), node_id))
            connection.commit()
        with self.assertRaises(StaleGraphError):
            GraphQuery(stale_path)
        stale = self.cli("hub_center", "--query-type", "symbol",
                         database=stale_path)
        self.assertEqual(stale["status"], "stale")
        self.assertEqual(stale["error"]["code"], "stale_graph")
        error = self.cli("hub_center", "--query-type", "symbol",
                         "--continuation", "{\"offset\": 0}",)
        self.assertEqual(error["status"], "error")
        self.assertEqual(error["error"]["code"], "invalid_input")

    def test_cli_runs_as_module_process(self) -> None:
        completed = self.run_process(
            ["composite-query", "hub_center", "--query-type", "symbol",
             "--database", str(self.database), "--json"])
        self.assertEqual(completed.returncode, 0,
                         completed.stderr.decode("utf-8", "replace"))
        parsed = json.loads(completed.stdout.decode("utf-8"))
        self.assertEqual(parsed["schema"], COMPOSITE_SCHEMA)
        self.assertEqual(parsed["status"], "available")


class CompositeCompatibilityTests(_Fixture):
    def test_existing_cli_commands_remain_and_only_composite_query_is_added(self) -> None:
        choices = _subparser_choices(cli.build_parser())
        self.assertEqual(choices, BASE_PARSER_NAMES | {"composite-query"})
        self.assertEqual(len(BASE_PARSER_NAMES), 38)

    def test_task_context_public_output_unchanged(self) -> None:
        with self.query() as engine:
            value = engine.task_context("hub_center")
            again = engine.task_context("hub_center")
        self.assertEqual(payload(value), payload(again))
        self.assertEqual(value["version"], "task-context-v0")
        self.assertEqual(sorted(value.keys()), [
            "anchor", "base_commit", "candidates", "expansion_handles",
            "primary_targets", "relations", "repository", "source_spans",
            "status", "truncation", "version"])
        self.assertEqual(value["truncation"]["max_serialized_chars"], 6000)
        self.assertNotIn("budget", value)
        self.assertNotIn("definition_flags", value)
        for fact in value["primary_targets"]:
            self.assertNotIn("definition_flag", fact)
        cli_output = cli.run(cli.build_parser().parse_args(
            ["task-context", "hub_center", "--database", str(self.database),
             "--json"]))
        self.assertEqual(payload(cli_output), payload(value))

    def test_explain_symbol_output_unchanged_and_uncontaminated(self) -> None:
        with self.query() as engine:
            explained = engine.explain_symbol("hub_center")
        text = json.dumps(explained, sort_keys=True)
        self.assertNotIn(COMPOSITE_SCHEMA, text)
        self.assertNotIn("definition_flags", explained)
        self.assertIn("bundle", explained)
        self.assertIn("primary_evidence", explained["bundle"])

    def test_supported_queries_registry_untouched(self) -> None:
        supported = CAPABILITY_CONTRACT["defect"]["supported_queries"]
        self.assertEqual(len(supported), len(QUERY_NAMES))
        self.assertEqual(set(supported), set(QUERY_NAMES))
        self.assertNotIn("composite-query", supported)
        self.assertNotIn("composite_query", supported)

    def test_context_budget_cli_output_unchanged(self) -> None:
        with self.query() as engine:
            retrieval = engine.retrieve("hub_center", limit=15)
        candidates_file = Path(self.temp.name) / "candidates.json"
        candidates_file.write_text(json.dumps({"candidates": retrieval["candidates"]}),
                                   encoding="utf-8")
        output = cli.run(cli.build_parser().parse_args(
            ["context-budget", "--candidates-file", str(candidates_file),
             "--budget", "2000", "--database", str(self.database), "--json"]))
        with self.query() as engine:
            expected = engine.assemble_context(retrieval["candidates"], 2000)
        self.assertEqual(output, expected)


if __name__ == "__main__":
    unittest.main()
