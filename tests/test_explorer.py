"""S3 (#191): read-only Graph Explorer operations.

The Explorer is a bounded, parameterized facade over GraphQuery: no SQL input,
no writes, deterministic pages and explicit truncation. S1 decl/def group and
S2 test-marker integration are exercised only when those contracts are present
in the graph (the stacked PRs land them independently); the core operations
must work on the current graph.
"""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from provenlattice import cli
from provenlattice.explorer import GraphExplorer, explore
from provenlattice.graph import full_index
from provenlattice.query import GraphQuery


def write(root: Path, relative: str, value: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf-8")


FIXTURE = {
    "src/a.c": (
        "void foo(int x) { (void)x; }\n"
        "void bar(void) { foo(1); }\n"
        "void baz(void) { bar(); }\n"
        "char *p = 0;\n"
        "void use_ref(void) { char *q = p; (void)q; }\n"
    ),
}


class ExplorerBase(unittest.TestCase):
    FIXTURE = FIXTURE

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "repo"
        for relative, value in self.FIXTURE.items():
            write(self.root, relative, value)
        self.database = Path(self.temp.name) / "graph.db"
        full_index(self.root, self.database)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def run_op(self, operation: str, **params) -> dict:
        return explore(self.root, operation, database=self.database, **params)


class CoreOperationTests(ExplorerBase):
    def test_describe_exposes_no_sql(self) -> None:
        result = self.run_op("describe")
        self.assertEqual(result["status"], "available")
        data = result["data"]
        self.assertTrue(data["read_only"])
        self.assertIn("neighbors", data["operations"])
        self.assertIn("CALLS", data["edge_types"])
        self.assertEqual(data["sql"], "not accepted; use the structured operations")

    def test_find_symbol_and_pagination(self) -> None:
        result = self.run_op("find_symbol", name="foo")
        self.assertEqual(result["status"], "available")
        nodes = result["data"]["nodes"]
        self.assertEqual([node["name"] for node in nodes], ["foo"])
        paged = self.run_op("find_symbol", name="foo", limit=1, cursor=0)
        self.assertEqual(paged["data"]["pagination"]["returned"], 1)
        over = self.run_op("find_symbol", name="foo", limit=0)
        self.assertEqual(over["status"], "failed")
        self.assertEqual(over["error"]["code"], "invalid_parameter")

    def test_neighbors_direction_types_and_depth(self) -> None:
        outgoing = self.run_op("neighbors", anchor="bar", direction="out",
                               edge_types=["CALLS"], depth=1)
        names = [node["name"] for node in outgoing["data"]["nodes"]]
        self.assertIn("foo", names)
        self.assertIn("bar", names)
        incoming = self.run_op("neighbors", anchor="foo", direction="in",
                               edge_types=["CALLS"], depth=1)
        names = [node["name"] for node in incoming["data"]["nodes"]]
        self.assertIn("bar", names)
        deep = self.run_op("neighbors", anchor="foo", direction="in",
                           edge_types=["CALLS"], depth=2)
        names = [node["name"] for node in deep["data"]["nodes"]]
        self.assertIn("bar", names)
        self.assertIn("baz", names)

    def test_callers_callees_and_references(self) -> None:
        callers = self.run_op("callers", anchor="foo")
        self.assertEqual([item["name"] for item in callers["data"]["callers"]],
                         ["bar"])
        callees = self.run_op("callees", anchor="baz")
        self.assertEqual([item["name"] for item in callees["data"]["callees"]],
                         ["bar"])

    def test_impact_is_reverse_reach(self) -> None:
        result = self.run_op("impact", anchor="foo", depth=2)
        names = [node["name"] for node in result["data"]["nodes"]]
        self.assertIn("bar", names)
        self.assertIn("baz", names)

    def test_subgraph_budget_and_validation(self) -> None:
        result = self.run_op("subgraph", anchor="foo", max_hops=1,
                             max_nodes=2)
        self.assertEqual(result["status"], "available")
        self.assertLessEqual(len(result["data"]["nodes"]), 2)
        bad = self.run_op("subgraph", anchor="foo", max_hops=99)
        self.assertEqual(bad["status"], "failed")
        self.assertEqual(bad["error"]["code"], "invalid_parameter")

    def test_evidence_and_aggregates(self) -> None:
        evidence = self.run_op("evidence", anchor="foo", max_evidence=5)
        self.assertEqual(evidence["status"], "available")
        self.assertIn("bundle", evidence["data"])
        counts = self.run_op("count", node_kind="Function")
        self.assertEqual(counts["data"]["nodes"], 4)
        summary = self.run_op("summary", by="kind")
        self.assertEqual(summary["data"]["counts"]["Function"], 4)

    def test_fail_closed_errors(self) -> None:
        unknown = self.run_op("drop_table")
        self.assertEqual(unknown["status"], "failed")
        self.assertEqual(unknown["error"]["code"], "unknown_operation")
        edge = self.run_op("neighbors", anchor="foo", edge_types=["BOGUS"])
        self.assertEqual(edge["status"], "failed")
        self.assertEqual(edge["error"]["code"], "invalid_parameter")
        direction = self.run_op("neighbors", anchor="foo", direction="sideways")
        self.assertEqual(direction["status"], "failed")
        anchor = self.run_op("callers", anchor="does_not_exist")
        self.assertEqual(anchor["status"], "failed")
        self.assertEqual(anchor["error"]["code"], "unknown_symbol")
        extra = self.run_op("find_symbol", name="foo", sql="SELECT 1")
        self.assertEqual(extra["status"], "failed")
        self.assertEqual(extra["error"]["code"], "invalid_parameter")

    def test_read_only_and_deterministic(self) -> None:
        with closing(sqlite3.connect(self.database)) as connection:
            before = tuple(connection.execute(
                f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("nodes", "edges", "raw_references"))
        first = self.run_op("neighbors", anchor="foo", depth=2)
        second = self.run_op("neighbors", anchor="foo", depth=2)
        with closing(sqlite3.connect(self.database)) as connection:
            after = tuple(connection.execute(
                f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("nodes", "edges", "raw_references"))
        self.assertEqual(before, after)
        self.assertEqual(json.dumps(first["data"], sort_keys=True),
                         json.dumps(second["data"], sort_keys=True))

    def test_cli_parser_accepts_explore(self) -> None:
        parser = cli.build_parser()
        args = parser.parse_args([
            "explore", "repo", "--operation", "find_symbol", "--name", "foo",
            "--limit", "5", "--include-test",
        ])
        self.assertEqual(args.operation, "find_symbol")
        self.assertEqual(args.name, "foo")
        self.assertTrue(args.include_test)


class TestClassificationTests(ExplorerBase):
    # #212: count / summary read raw storage rows, whose metadata is JSON
    # text. They must still classify test nodes as test.
    FIXTURE = {
        "src/a.c": (
            "int compute(int x) { return x; }\n"
            "int main(void) { return compute(1); }\n"
        ),
        "tests/mock_a.c": "int compute(int x) { (void)x; return 0; }\n",
    }

    def test_count_and_summary_classify_test_nodes(self) -> None:
        test_nodes = self.run_op("count", is_test=True)["data"]["nodes"]
        production_nodes = self.run_op("count", is_test=False)["data"]["nodes"]
        self.assertGreater(test_nodes, 0)
        self.assertGreater(production_nodes, 0)
        summary = self.run_op("summary", by="is_test")["data"]["counts"]
        self.assertEqual(summary.get("test"), test_nodes)
        self.assertEqual(summary.get("production"), production_nodes)

    def test_metadata_text_and_mapping_read_the_same(self) -> None:
        from provenlattice.explorer import _encoded_metadata, _is_test

        self.assertTrue(_is_test({"metadata": json.dumps({"is_test": True})}))
        self.assertTrue(_is_test({"metadata": {"is_test": True}}))
        self.assertFalse(_is_test({"metadata": json.dumps({"is_test": False})}))
        self.assertEqual(_encoded_metadata({"metadata": "{oops"}), {})
        self.assertFalse(_is_test({"metadata": "{oops"}))


class CountParameterCombinationTests(ExplorerBase):
    # #217: count must combine node_kind + is_test and reject the
    # combinations it cannot answer, never silently drop a parameter.
    FIXTURE = {
        "src/a.c": (
            "int compute(int x) { return x; }\n"
            "int main(void) { return compute(1); }\n"
        ),
        "tests/test_a.c": "int compute(int x) { (void)x; return 0; }\n",
    }

    def test_node_kind_and_is_test_combine(self) -> None:
        functions = self.run_op("count", node_kind="Function")["data"]["nodes"]
        test_functions = self.run_op(
            "count", node_kind="Function", is_test=True)["data"]["nodes"]
        production_functions = self.run_op(
            "count", node_kind="Function", is_test=False)["data"]["nodes"]
        self.assertGreater(test_functions, 0)
        self.assertGreater(production_functions, 0)
        self.assertEqual(test_functions + production_functions, functions)

    def test_single_parameter_results_are_unchanged(self) -> None:
        self.assertEqual(
            self.run_op("count", is_test=True)["data"]["nodes"],
            self.run_op("count", node_kind="Function", is_test=True)["data"]["nodes"]
            + self.run_op("count", node_kind="File", is_test=True)["data"]["nodes"],
        )
        edges = self.run_op("count", edge_type="CALLS")["data"]
        self.assertIn("edges", edges)
        self.assertNotIn("nodes", edges)

    def test_edge_type_with_is_test_is_rejected(self) -> None:
        result = self.run_op("count", edge_type="CALLS", is_test=True)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"]["code"], "invalid_parameter")
        self.assertIn("edge_type", result["error"]["detail"])

    def test_node_kind_with_edge_type_is_rejected(self) -> None:
        result = self.run_op("count", node_kind="Function", edge_type="CALLS")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"]["code"], "invalid_parameter")


class DependencyIntegrationTests(ExplorerBase):
    """S1/S2-specific acceptance exercised only when their facts are present."""

    FIXTURE = {
        "src/api.h": "void timer_fn(int);\n",
        "src/api.c": "void timer_fn(int x) { (void)x; }\n",
        "src/caller.c": "void callit(void) { timer_fn(1); }\n",
        "src/only.c": "void prod_only(void) {}\n",
        "tests/test_use.c": "void test_use(void) { prod_only(); }\n",
    }

    def graph_has(self, query: str, params: tuple = ()) -> bool:
        with closing(sqlite3.connect(self.database)) as connection:
            return connection.execute(query, params).fetchone() is not None

    def test_decl_definition_group_when_s1_present(self) -> None:
        with GraphQuery(self.database) as query:
            result = query.get_callers("timer_fn")
        if "caller_group" not in result:
            self.skipTest("S1 decl/def group contract is not in this graph")
        self.assertEqual([item["name"] for item in result["data"]], ["callit"])
        explorer = self.run_op("callers", anchor="timer_fn")
        self.assertEqual(
            [item["name"] for item in explorer["data"]["callers"]], ["callit"])

    def test_test_caller_filter_when_s2_present(self) -> None:
        if not self.graph_has("SELECT 1 FROM nodes WHERE metadata LIKE '%\"is_test\"%'"):
            self.skipTest("S2 test metadata is not in this graph")
        default = self.run_op("callers", anchor="prod_only")
        names = [item["name"] for item in default["data"]["callers"]]
        self.assertNotIn("test_use", names)
        included = self.run_op("callers", anchor="prod_only", include_test=True)
        self.assertIn("test_use",
                      [item["name"] for item in included["data"]["callers"]])


if __name__ == "__main__":
    unittest.main()
