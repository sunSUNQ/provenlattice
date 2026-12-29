"""PL-02 (#231): composite-query dual-mode contract tests.

Symbol mode reuses one shared task-context V0 composition + definition flags +
optional one-hop relations; task mode delegates candidate retrieval to PL-01
(``retrieve``) and the byte budget / slicing / omission / pagination cursor to
PL-03 (``assemble_context``).  The composite entry never trims by itself and
keeps every existing CLI command unchanged.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from provenlattice import cli
from provenlattice.analysis import CAPABILITY_CONTRACT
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

SOURCES = {
    "src/hub.py": HUB_SRC,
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


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def payload(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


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


class CompositeSymbolModeTests(_Fixture):
    def test_available_default_envelope_and_q2_equivalence(self) -> None:
        with self.query() as engine:
            task_context = engine.task_context("hub_center")
            definition = engine.get_definition("hub_center")
            result = engine.composite_query("hub_center", query_type="symbol")
        self.assertEqual(result["schema"], COMPOSITE_SCHEMA)
        self.assertEqual(result["query"], "hub_center")
        self.assertEqual(result["query_type"], "symbol")
        self.assertEqual(result["status"], "available")
        for key in ("target", "definition_flags", "source_spans", "candidates",
                    "ambiguous", "source", "truncation", "continuation"):
            self.assertIn(key, result)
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
        self.assertEqual(target["signature"], data["signature"])
        self.assertIsNone(target["definition_flag"])  # Python: not inferred
        self.assertEqual(result["source_spans"], task_context["source_spans"])
        self.assertEqual(result["candidates"], task_context["candidates"])
        self.assertEqual(result["ambiguous"], [])
        self.assertEqual(result["callers"], [])
        self.assertEqual(result["callees"], [])
        self.assertEqual(result["references"], [])
        self.assertEqual(result["truncation"]["omitted"],
                         {"primary_targets": 0, "relations": 0, "candidates": 0,
                          "source_spans": 0, "callers": 0, "callees": 0,
                          "references": 0})
        self.assertEqual(result["definition_flags"][0]["definition_flag"], None)
        self.assertEqual(result["definition_flags"][0]["origin"], "target")
        self.assertEqual(result["source"]["mode"], "symbol")
        self.assertEqual(result["source"]["sections"]["source_spans"], "task-context")

    def test_include_source_false_keeps_location_and_flags(self) -> None:
        full = self.composite("hub_center", query_type="symbol")
        bare = self.composite("hub_center", query_type="symbol", include_source=False)
        self.assertEqual(bare["source_spans"], [])
        self.assertTrue(full["source_spans"])
        for key in ("target", "definition_flags", "candidates", "ambiguous", "status"):
            self.assertEqual(bare[key], full[key], key)

    def test_one_hop_relations_match_manual_commands(self) -> None:
        with self.query() as engine:
            callers = engine.get_callers("hub_center")["data"]
            callees = engine.get_callees("hub_center")["data"]
            references = engine.get_references("leaf_fn")["data"]
        result = self.composite("hub_center", query_type="symbol",
                                include_callers=True, include_callees=True)
        self.assertEqual(result["callers"], callers)
        self.assertEqual(result["callees"], callees)
        self.assertEqual(result["references"], [])
        # one hop only: top_caller calls caller_00, never hub_center directly
        names = {item["qualified_name"] for item in result["callers"]}
        self.assertEqual(names, {f"src.hub.caller_{i:02d}" for i in range(6)})
        self.assertNotIn("src.hub.top_caller", names)
        self.assertEqual({item["qualified_name"] for item in result["callees"]},
                         {"src.hub.leaf_fn"})
        refs = self.composite("leaf_fn", query_type="symbol", include_references=True)
        self.assertEqual(refs["references"], references)
        self.assertEqual({item["qualified_name"] for item in refs["references"]},
                         {"src.hub.ref_user"})
        self.assertEqual(refs["callers"], [])
        self.assertEqual(refs["source"]["sections"]["references"], "references")
        self.assertIsNone(refs["source"]["sections"]["callers"])

    def test_empty_relations_return_empty_lists_without_error(self) -> None:
        result = self.composite("ref_user", query_type="symbol",
                                include_callers=True, include_callees=True,
                                include_references=True)
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["callers"], [])
        self.assertEqual(result["callees"], [])
        self.assertEqual(result["references"], [])

    def test_relation_lists_bounded_by_candidate_limit_with_truncation(self) -> None:
        with self.query() as engine:
            callers = engine.get_callers("hub_center")["data"]
        result = self.composite("hub_center", query_type="symbol",
                                include_callers=True, candidate_limit=2)
        self.assertEqual(len(callers), 6)
        self.assertEqual(result["callers"], callers[:2])
        self.assertTrue(result["truncation"]["truncated"])
        self.assertEqual(result["truncation"]["omitted"]["callers"], 4)
        default = self.composite("hub_center", query_type="symbol",
                                 include_callers=True)
        self.assertEqual(len(default["callers"]), 6)
        self.assertFalse(default["truncation"]["truncated"])
        wide = self.composite("hub_center", query_type="symbol",
                              include_callers=True, candidate_limit=20)
        self.assertEqual(wide["callers"], callers)
        # relations are bounded by the same candidate_limit budget input
        self.assertEqual(CANDIDATE_CAP, 15)

    def test_symbol_candidates_bounded_by_candidate_limit(self) -> None:
        with self.query() as engine:
            task_context = engine.task_context("uses_ghost")
        self.assertGreater(len(task_context["candidates"]), 1)
        full = self.composite("uses_ghost", query_type="symbol")
        self.assertEqual(full["candidates"], task_context["candidates"])
        limited = self.composite("uses_ghost", query_type="symbol",
                                 candidate_limit=1)
        self.assertEqual(limited["candidates"], task_context["candidates"][:1])
        self.assertEqual(limited["truncation"]["omitted"]["candidates"],
                         len(task_context["candidates"]) - 1)
        self.assertTrue(limited["truncation"]["truncated"])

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
        self.assertEqual(result["callers"], callers["data"])
        self.assertEqual(result["caller_group"], callers["caller_group"])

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
        self.assertEqual(result["source"]["sections"]["target"], None)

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
                                    "callees", "references", "raw-references"])
        self.assertTrue(set(commands) <= resolved)
        for entry in result["continuation"]["entries"]:
            output = self.run_entry(entry)
            self.assertIsInstance(output, dict)
            self.assertNotEqual(output.get("status"), "error")
        raw_entries = [entry for entry in ghost["continuation"]["entries"]
                       if entry["command"] == "raw-references"]
        self.assertEqual(len(raw_entries), 3)
        self.assertEqual({entry["args"]["raw_name"] for entry in raw_entries},
                         {"x", "ghost_fn", "phantom_fn"})
        for entry in raw_entries:
            self.assertTrue(entry["args"]["owner_symbol_id"].startswith("symbol:"))
            output = self.run_entry(entry)
            self.assertTrue(output["data"])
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

    def manual(self, text: str = TASK_TEXT, budget: int = 6000, limit: int = 15,
               cursor=None):
        with self.query() as engine:
            retrieval = engine.retrieve(text, limit=limit)
            assembly = engine.assemble_context(retrieval["candidates"], budget,
                                               omitted_cursor=cursor)
        return retrieval, assembly

    def test_available_task_mode_equivalence_with_pl01_and_pl03(self) -> None:
        retrieval, assembly = self.manual()
        result = self.composite(self.TASK_TEXT, query_type="task")
        self.assertEqual(result["schema"], COMPOSITE_SCHEMA)
        self.assertEqual(result["query_type"], "task")
        self.assertEqual(result["status"], "available")
        self.assertIsNone(result["target"])
        self.assertTrue(retrieval["candidates"])
        self.assertEqual(result["candidates"], assembly["units"])
        expected_spans = [{"slice_id": slice_id, **assembly["slices"][slice_id]}
                          for slice_id in sorted(assembly["slices"])]
        self.assertEqual(result["source_spans"], expected_spans)
        self.assertEqual(result["budget"], assembly["budget"])
        self.assertEqual(result["budget_status"], assembly["status"])
        self.assertEqual(result["omitted_by_budget"], assembly["omitted_by_budget"])
        self.assertEqual(result["truncation"]["truncated"],
                         assembly["truncation"]["truncated"])
        self.assertEqual(result["truncation"]["omitted_by_budget"],
                         assembly["truncation"]["omitted_by_budget"])
        self.assertEqual(result["truncation"]["next_offset"],
                         assembly["truncation"]["next_offset"])
        self.assertEqual(result["truncation"]["omitted_count"],
                         assembly["omitted_count"])
        self.assertEqual(result["truncation"]["omitted_by_budget_count"],
                         assembly["omitted_by_budget_count"])
        self.assertEqual(result["truncation"]["omitted_slice_count"],
                         assembly["omitted_slice_count"])
        self.assertEqual(result["truncation"]["dedup_slice_count"],
                         assembly["dedup_slice_count"])
        self.assertEqual(result["continuation"]["cursor"],
                         assembly["continuation"]["cursor"])
        self.assertEqual(result["continuation"]["next_record_minimum_bytes"],
                         assembly["continuation"]["next_record_minimum_bytes"])
        self.assertEqual(result["continuation"]["entries"][:len(
            assembly["continuation"]["entries"])], assembly["continuation"]["entries"])
        self.assertEqual(result["callers"], [])
        self.assertEqual(result["callees"], [])
        self.assertEqual(result["references"], [])
        self.assertEqual(result["source"]["components"], ["retrieval", "context-budget"])
        self.assertEqual(result["source"]["sections"]["candidates"],
                         "retrieval+context-budget")
        # definition flags are the delivered PL-03 nav flags, never inferred
        for unit, flag in zip(assembly["units"], result["definition_flags"]):
            self.assertEqual(flag["definition_flag"], unit["nav"]["definition_flag"])
            self.assertEqual(flag["symbol_id"], unit["nav"]["symbol_id"])
            self.assertEqual(flag["source"], "context-budget")

    def test_candidate_limit_is_handed_to_pl01(self) -> None:
        retrieval, assembly = self.manual(limit=3)
        result = self.composite(self.TASK_TEXT, query_type="task", candidate_limit=3)
        self.assertLessEqual(len(retrieval["candidates"]), 3)
        self.assertEqual(result["candidates"], assembly["units"])
        self.assertEqual(result["source_spans"],
                         [{"slice_id": sid, **assembly["slices"][sid]}
                          for sid in sorted(assembly["slices"])])

    def test_budget_is_delegated_to_pl03_not_self_trimmed(self) -> None:
        for budget in (1200, 1500, 2000):
            retrieval, assembly = self.manual(budget=budget)
            result = self.composite(self.TASK_TEXT, query_type="task",
                                    context_budget=budget)
            self.assertEqual(result["status"], "available")
            self.assertEqual(result["budget_status"], assembly["status"])
            self.assertEqual(result["candidates"], assembly["units"])
            self.assertEqual(result["budget"], assembly["budget"])
            self.assertEqual(result["omitted_by_budget"], assembly["omitted_by_budget"])
            self.assertEqual(result["source_spans"],
                             [{"slice_id": sid, **assembly["slices"][sid]}
                              for sid in sorted(assembly["slices"])])
            self.assertEqual(result["truncation"],
                             {"truncated": bool(assembly["truncation"]["truncated"]),
                              "omitted_by_budget": assembly["truncation"]["omitted_by_budget"],
                              "next_offset": assembly["truncation"]["next_offset"],
                              "omitted_count": assembly["omitted_count"],
                              "omitted_by_budget_count": assembly["omitted_by_budget_count"],
                              "omitted_slice_count": assembly["omitted_slice_count"],
                              "dedup_slice_count": assembly["dedup_slice_count"]})
        tiny = self.composite(self.TASK_TEXT, query_type="task", context_budget=300)
        self.assertEqual(tiny["budget_status"], "budget_insufficient")
        self.assertFalse(tiny["budget"]["budget_satisfied"])
        self.assertEqual(tiny["budget"]["exception"]["reason"],
                         "requested_below_minimum_legal_response")

    def test_pagination_cursor_resumes_through_continuation_input(self) -> None:
        with self.query() as engine:
            retrieval = engine.retrieve(self.TASK_TEXT, limit=15)
            candidates = retrieval["candidates"]
            chosen = None
            for budget in range(1000, 3000, 10):
                probe = engine.assemble_context(candidates, budget)
                if probe["continuation"]["cursor"] and probe["omitted_by_budget"]:
                    chosen = (budget, probe)
                    break
        self.assertIsNotNone(chosen, "fixture must yield a paginated omitted page")
        budget, first = chosen
        page1 = self.composite(self.TASK_TEXT, query_type="task",
                               context_budget=budget)
        self.assertEqual(page1["candidates"], first["units"])
        self.assertEqual(page1["continuation"]["cursor"],
                         first["continuation"]["cursor"])
        self.assertIsNotNone(page1["continuation"]["cursor"])
        with self.query() as engine:
            expected_page2 = engine.assemble_context(
                candidates, budget, omitted_cursor=first["continuation"]["cursor"])
        page2 = self.composite(self.TASK_TEXT, query_type="task",
                               context_budget=budget,
                               continuation=page1["continuation"]["cursor"])
        self.assertEqual(page2["candidates"], expected_page2["units"])
        self.assertEqual(page2["omitted_by_budget"],
                         expected_page2["omitted_by_budget"])
        self.assertEqual(page2["continuation"]["cursor"],
                         expected_page2["continuation"]["cursor"])
        self.assertNotEqual(payload(page1["omitted_by_budget"]),
                            payload(page2["omitted_by_budget"]))
        # budget change invalidates the previous cursor (digest binds budget)
        with self.assertRaises(ValueError):
            self.composite(self.TASK_TEXT, query_type="task",
                           context_budget=budget + 100,
                           continuation=page1["continuation"]["cursor"])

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
        self.assertFalse(result["truncation"]["truncated"])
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

    def test_symbol_mode_adds_no_query_beyond_one_task_context_composition(self) -> None:
        with self.CountingQuery(self.database) as query:
            query.composite_query("hub_center", query_type="symbol",
                                  include_source=True, include_callers=True,
                                  include_callees=True, include_references=True)
            composite_calls = dict(query.calls)
        with self.CountingQuery(self.database) as query:
            query.task_context("hub_center")
            baseline_calls = dict(query.calls)
        self.assertEqual(baseline_calls["task_context"], 1)
        self.assertEqual(composite_calls, {**baseline_calls, "task_context": 0})
        self.assertEqual(composite_calls["get_definition"], 0)
        self.assertEqual(composite_calls["get_callers"], 1)
        self.assertEqual(composite_calls["get_callees"], 1)
        self.assertEqual(composite_calls["get_references"], 1)
        self.assertEqual(composite_calls["get_raw_references"], 1)
        self.assertEqual(composite_calls["retrieve"], 0)
        self.assertEqual(composite_calls["assemble_context"], 0)

    def test_symbol_mode_relations_are_shared_not_requeried(self) -> None:
        with self.CountingQuery(self.database) as query:
            query.composite_query("hub_center", query_type="symbol",
                                  include_callers=True, include_callees=True,
                                  include_references=True, candidate_limit=2)
            calls = dict(query.calls)
        self.assertEqual(calls["get_callers"], 1)
        self.assertEqual(calls["get_callees"], 1)
        self.assertEqual(calls["get_references"], 1)

    def test_symbol_mode_does_not_requery_source_files(self) -> None:
        real_read_text = Path.read_text
        counts = {"n": 0}

        def counting_read_text(path_self, *args, **kwargs):
            counts["n"] += 1
            return real_read_text(path_self, *args, **kwargs)

        with mock.patch.object(Path, "read_text", counting_read_text):
            with self.query() as query:
                query.task_context("hub_center")
            baseline = counts["n"]
            counts["n"] = 0
            with self.query() as query:
                query.composite_query("hub_center", query_type="symbol",
                                      include_source=True, include_callers=True,
                                      include_callees=True, include_references=True)
            composite = counts["n"]
        self.assertEqual(composite, baseline)

    def test_task_mode_queries_pl01_once_and_pl03_once(self) -> None:
        with self.CountingQuery(self.database) as query:
            query.composite_query("task_item_03 task_item_07", query_type="task",
                                  context_budget=1500)
            calls = dict(query.calls)
        self.assertEqual(calls["retrieve"], 1)
        self.assertEqual(calls["assemble_context"], 1)
        for key in ("task_context", "get_callers", "get_callees",
                    "get_references"):
            self.assertEqual(calls[key], 0, key)


class CompositeCliTests(_Fixture):
    def cli(self, *args: str, database: Path | None = None) -> dict:
        argv = ["composite-query", *args, "--database",
                str(database or self.database), "--json"]
        return cli.run(cli.build_parser().parse_args(argv))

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
        with self.query() as engine:
            retrieval = engine.retrieve("task_item_03 task_item_07", limit=15)
            budget = None
            for candidate_budget in range(1000, 3000, 10):
                probe = engine.assemble_context(retrieval["candidates"],
                                                candidate_budget)
                if probe["continuation"]["cursor"] and probe["omitted_by_budget"]:
                    budget = candidate_budget
                    break
        self.assertIsNotNone(budget)
        page1 = self.cli("task_item_03 task_item_07", "--query-type", "task",
                         "--context-budget", str(budget))
        cursor = page1["continuation"]["cursor"]
        self.assertIsNotNone(cursor)
        page2 = self.cli("task_item_03 task_item_07", "--query-type", "task",
                         "--context-budget", str(budget),
                         "--continuation", json.dumps(cursor))
        self.assertNotEqual(payload(page2["omitted_by_budget"]),
                            payload(page1["omitted_by_budget"]))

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
        import subprocess
        import sys
        import os
        env = dict(os.environ)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "src")
        completed = subprocess.run(
            [sys.executable, "-m", "provenlattice.cli", "composite-query",
             "hub_center", "--query-type", "symbol", "--database",
             str(self.database), "--json"],
            capture_output=True, text=True, encoding="utf-8", env=env, timeout=120)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        parsed = json.loads(completed.stdout)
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
