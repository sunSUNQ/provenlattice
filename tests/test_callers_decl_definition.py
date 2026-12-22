"""C/C++ callers across a declaration/definition pair (#189).

A prototype and its definition are two graph nodes when the prototype omits a
parameter name (`(int)` vs `(int x)`). The resolver keeps the call's raw
reference ambiguous across both nodes, so a plain `get_callers` anchored on the
definition used to lose every caller. These tests freeze the logical-group
answer:

* callers of a safe C/C++ declaration/definition group are returned once, with
  the group targets and the ambiguous reference as provenance;
* overloads, cross-TU statics and unrelated same-name functions are never
  merged -- they stay fail-closed with a limitation;
* a function with no sibling node keeps the legacy callers shape.
"""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from provenlattice.graph import full_index
from provenlattice.query import GraphQuery


def write(root: Path, relative: str, value: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf-8")


class CallersDeclDefinitionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "repo"
        self.database = Path(self.temp.name) / "graph.db"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def build(self, files: dict[str, str]) -> None:
        for relative, value in files.items():
            write(self.root, relative, value)
        full_index(self.root, self.database)

    def callers(self, symbol: str, **kwargs) -> dict:
        with GraphQuery(self.database) as query:
            return query.get_callers(symbol, **kwargs)

    def node_ids(self, name: str) -> list[str]:
        with closing(sqlite3.connect(self.database)) as connection:
            return [row[0] for row in connection.execute(
                "SELECT id FROM nodes WHERE name=? ORDER BY id", (name,))]

    def test_header_declaration_source_definition_third_file_caller(self) -> None:
        self.build({
            "src/api.h": "void timer_fn(int);\n",
            "src/api.c": "void timer_fn(int x) { (void)x; }\n",
            "src/caller.c": '#include "api.h"\nvoid callit(void) { timer_fn(1); }\n',
        })
        result = self.callers("timer_fn")
        self.assertEqual([item["qualified_name"] for item in result["data"]],
                         ["callit"])
        caller = result["data"][0]
        self.assertEqual(caller["relation"], "CALLS")
        group = result["caller_group"]
        self.assertEqual(len(group["members"]), 2)
        self.assertIsNone(group["limitation"])
        self.assertEqual(group["ambiguous_references"], 1)
        self.assertEqual(caller["caller_targets"], sorted(group["members"]))
        self.assertEqual(
            [reference["status"] for reference in caller["caller_references"]],
            ["ambiguous"])
        self.assertEqual(set(caller["caller_references"][0]["targets"]),
                         set(group["members"]))
        self.assertTrue(any(
            item.get("relation") == "CALLS"
            and item.get("metadata", {}).get("resolution_status") == "ambiguous"
            for item in result["evidence"]))

        # Either end of the group is a valid anchor for the same caller.
        for symbol_id in self.node_ids("timer_fn"):
            by_id = self.callers(symbol_id)
            self.assertEqual(
                [item["qualified_name"] for item in by_id["data"]], ["callit"])
            self.assertEqual(len(by_id["data"]), 1)

    def test_same_file_prototype_definition_caller(self) -> None:
        self.build({
            "src/a.c": (
                "void f(int);\n"
                "void f(int x) { (void)x; }\n"
                "void use(void) { f(1); }\n"
            ),
        })
        result = self.callers("f")
        self.assertEqual([item["qualified_name"] for item in result["data"]],
                         ["use"])
        self.assertEqual(len(result["caller_group"]["members"]), 2)
        self.assertEqual(result["caller_group"]["ambiguous_references"], 1)

    def test_pointer_spacing_in_signature_is_equivalent(self) -> None:
        self.build({
            "src/ptr.h": "void ptr_fn(const char *name);\n",
            "src/ptr.c": "void ptr_fn(const char* s) { (void)s; }\n",
            "src/ptr_caller.c": (
                "void use_ptr(void) { ptr_fn(\"x\"); }\n"
            ),
        })
        result = self.callers("ptr_fn")
        self.assertEqual(
            [item["qualified_name"] for item in result["data"]],
            ["use_ptr"])
        self.assertEqual(len(result["caller_group"]["members"]), 2)

    def test_overloads_are_not_merged(self) -> None:
        self.build({
            "src/api.cpp": (
                "int foo(int x) { return x; }\n"
                "int foo(double y) { return 0; }\n"
            ),
            "src/caller.cpp": "void use(void) { foo(1); }\n",
        })
        result = self.callers("foo")
        self.assertEqual(result["data"], [])
        group = result["caller_group"]
        self.assertIn("signature_incompatible", group["limitation"])
        self.assertGreaterEqual(group["skipped_ambiguous_references"], 1)

    def test_static_functions_do_not_merge_across_files(self) -> None:
        self.build({
            "src/a.c": (
                "static void helper(int x) { (void)x; }\n"
                "void use_a(void) { helper(1); }\n"
            ),
            "src/b.c": (
                "static void helper(int x) { (void)x; }\n"
                "void use_b(void) { helper(2); }\n"
            ),
        })
        by_name = self.callers("helper")
        # #211: a by-name query that spans two incompatible groups answers
        # nothing and says so, instead of silently anchoring on one of them.
        self.assertEqual(by_name["data"], [])
        self.assertTrue(by_name["caller_group"]["target_ambiguous"])
        self.assertEqual(len(by_name["caller_group"]["other_anchors"]), 1)
        self.assertIn("linkage_incompatible", by_name["caller_group"]["limitation"])
        names = set()
        for symbol_id in self.node_ids("helper"):
            result = self.callers(symbol_id)
            names.update(item["qualified_name"] for item in result["data"])
        self.assertEqual(names, {"use_a", "use_b"})

    def test_c_and_cpp_source_definitions_are_not_merged(self) -> None:
        # A header is the only cross-language bridge; two same-named source
        # definitions in .c and .cpp are not assumed to share a linker symbol.
        self.build({
            "src/a.c": (
                "void cross(void) {}\n"
                "void use_c(void) { cross(); }\n"
            ),
            "src/b.cpp": (
                "void cross(void) {}\n"
                "void use_cpp(void) { cross(); }\n"
            ),
        })
        result = self.callers("cross")
        # #211: two source definitions in different languages are two groups;
        # a by-name query reports the ambiguity instead of picking one.
        self.assertEqual(result["data"], [])
        self.assertTrue(result["caller_group"]["target_ambiguous"])
        self.assertIn("linkage_incompatible",
                      result["caller_group"]["limitation"])
        by_id = {}
        for symbol_id in self.node_ids("cross"):
            by_id[symbol_id] = [
                item["qualified_name"] for item in self.callers(symbol_id)["data"]]
        self.assertEqual(sorted(sum(by_id.values(), [])), ["use_c", "use_cpp"])

    def test_single_function_keeps_legacy_callers_shape(self) -> None:
        self.build({
            "src/a.c": (
                "void g(int x) { (void)x; }\n"
                "void use(void) { g(1); }\n"
            ),
        })
        result = self.callers("g")
        self.assertEqual([item["qualified_name"] for item in result["data"]],
                         ["use"])
        self.assertNotIn("caller_group", result)
        self.assertIn("edge_metadata", result["data"][0])

    def test_same_name_test_mock_keeps_production_callers(self) -> None:
        # #210: a same-named mock in tests/ is a different function, not a
        # second definition of the production one. The production group stays
        # {declaration, definition} and keeps its production caller.
        self.build({
            "include/api.h": "int compute(int);\n",
            "src/api.c": '#include "api.h"\nint compute(int x) { return x * 2; }\n',
            "src/main.c": '#include "api.h"\nint main(void) { return compute(3); }\n',
            "tests/test_api.c": (
                '#include "api.h"\nint test_run(void) { return compute(1); }\n'
            ),
            "tests/mock_api.c": "int compute(int x) { (void)x; return 0; }\n",
        })
        result = self.callers("compute")
        self.assertEqual([item["qualified_name"] for item in result["data"]],
                         ["main"])
        group = result["caller_group"]
        self.assertEqual(len(group["members"]), 2)
        self.assertIsNone(group["limitation"])
        self.assertGreaterEqual(group["test_excluded"], 1)

        # Either production end of the group answers the same way.
        for symbol_id in self.production_node_ids("compute"):
            by_id = self.callers(symbol_id)
            self.assertEqual(
                [item["qualified_name"] for item in by_id["data"]], ["main"])

        # The test caller also names the mock, so it is never attributed to
        # the production group -- not even with include_test.
        with_test = self.callers("compute", include_test=True)
        self.assertEqual([item["qualified_name"] for item in with_test["data"]],
                         ["main"])

    def test_same_name_test_mock_is_not_merged_into_production_group(self) -> None:
        self.build({
            "include/api.h": "int compute(int);\n",
            "src/api.c": '#include "api.h"\nint compute(int x) { return x * 2; }\n',
            "src/main.c": '#include "api.h"\nint main(void) { return compute(3); }\n',
            "tests/mock_api.c": "int compute(int x) { (void)x; return 0; }\n",
            "tests/test_api.c": (
                '#include "api.h"\nint test_run(void) { return compute(1); }\n'
            ),
        })
        mock_id = self.mock_node_ids("compute")[0]
        group = self.callers("compute")["caller_group"]
        self.assertNotIn(mock_id, group["members"])
        # The mock keeps its own node; a call that also names the production
        # function stays fail-closed instead of being attributed to the mock.
        by_mock = self.callers(mock_id, include_test=True)
        self.assertEqual(by_mock["data"], [])

    def production_node_ids(self, name: str) -> list[str]:
        return [node_id for node_id in self.node_ids(name)
                if not self._is_test_node(node_id)]

    def mock_node_ids(self, name: str) -> list[str]:
        return [node_id for node_id in self.node_ids(name)
                if self._is_test_node(node_id)]

    def _is_test_node(self, symbol_id: str) -> bool:
        with closing(sqlite3.connect(self.database)) as connection:
            row = connection.execute(
                "SELECT metadata FROM nodes WHERE id=?", (symbol_id,)).fetchone()
        return bool(json.loads(row[0] or "{}").get("is_test"))

    def test_unrelated_static_does_not_hide_external_callers(self) -> None:
        # #211: a static same-named function in another translation unit
        # cannot be the target of main.c's call, so it must not make the
        # external group drop its real caller.
        self.build({
            "include/api.h": "int compute(int);\n",
            "src/api.c": '#include "api.h"\nint compute(int x) { return x * 2; }\n',
            "src/main.c": '#include "api.h"\nint main(void) { return compute(3); }\n',
            "src/other.c": (
                "static int compute(int x) { return x + 1; }\n"
                "int other_entry(int v) { return compute(v); }\n"
            ),
        })
        for symbol_id in self.production_node_ids("compute"):
            if self._relative_path(symbol_id) == "src/other.c":
                continue
            result = self.callers(symbol_id)
            self.assertEqual(
                [item["qualified_name"] for item in result["data"]], ["main"])
            self.assertGreaterEqual(
                result["caller_group"]["unreachable_candidates_excluded"], 1)
        by_name = self.callers("compute")
        self.assertEqual(by_name["data"], [])
        self.assertTrue(by_name["caller_group"]["target_ambiguous"])
        static_id = next(
            node_id for node_id in self.production_node_ids("compute")
            if self._relative_path(node_id) == "src/other.c")
        self.assertEqual(
            [item["qualified_name"] for item in self.callers(static_id)["data"]],
            ["other_entry"])

    def _relative_path(self, symbol_id: str) -> str:
        with closing(sqlite3.connect(self.database)) as connection:
            row = connection.execute(
                "SELECT metadata FROM nodes WHERE id=?", (symbol_id,)).fetchone()
        return str(json.loads(row[0] or "{}").get("relative_path") or "")

    def test_deterministic_group_answer(self) -> None:
        self.build({
            "src/api.h": "void timer_fn(int);\n",
            "src/api.c": "void timer_fn(int x) { (void)x; }\n",
            "src/caller.c": (
                "void callit(void) { timer_fn(1); }\n"
                "void callit2(void) { timer_fn(2); }\n"
            ),
        })
        first = self.callers("timer_fn")
        second = self.callers("timer_fn")
        self.assertEqual(
            json.dumps(first["data"], sort_keys=True),
            json.dumps(second["data"], sort_keys=True),
        )
        self.assertEqual(
            json.dumps(first["caller_group"], sort_keys=True),
            json.dumps(second["caller_group"], sort_keys=True),
        )


if __name__ == "__main__":
    unittest.main()
