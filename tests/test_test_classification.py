"""S2 (#190): test-code classification, roles and call-site isolation.

The contract is deliberately conservative: path/name rules classify files,
symbol names classify roles (mock/spy/fixture/test/unknown), production call
sites never bind test symbols, and production callers exclude test callers
unless `include_test=True` is explicit.
"""

import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from provenlattice import cli
from provenlattice.graph import PARSER_FACTS_VERSION, full_index
from provenlattice.query import GraphQuery
from provenlattice.resolver import CALL_KIND_VERSION
from provenlattice.scanner import (
    classify_test_path,
    classify_test_role,
    scan_repository,
)


def write(root: Path, relative: str, value: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf-8")


FIXTURE = {
    "src/helper.c": "void helper(int x) { (void)x; }\n",
    "src/prod.c": "void prod(void) { helper(1); }\n",
    "src/only.c": "void prod_only(void) {}\n",
    "src/use_only.c": "void prod_use(void) { prod_only(); }\n",
    "src/caller.c": "void call_mock(void) { mock_helper(); }\n",
    "tests/test_use.c": "void test_use(void) { prod_only(); }\n",
    "tests/test_mock.c": (
        "void helper(int x) { (void)x; }\n"
        "void mock_helper(void) {}\n"
        "void spy_helper(void) {}\n"
        "void test_mock(void) { helper(3); mock_helper(); spy_helper(); }\n"
    ),
    "src/latest.c": "void latest(void) {}\n",
    "contest.c": "void contest(void) {}\n",
}


class TestPathClassificationTests(unittest.TestCase):
    def test_directory_and_filename_rules(self) -> None:
        cases = {
            "tests/test_foo.c": "dir:tests",
            "test/foo.cpp": "dir:test",
            "src/__tests__/foo.py": "dir:__tests__",
            "test_foo.py": "glob:test_*.py",
            "foo_test.py": "glob:*_test.py",
            "FooTest.java": "glob:*Test.java",
            "foo_test.cpp": "glob:*_test.cpp",
            "foo_test.h": "glob:*_test.h",
        }
        for path, pattern in cases.items():
            with self.subTest(path=path):
                is_test, matched = classify_test_path(path)
                self.assertTrue(is_test)
                self.assertEqual(matched, pattern)

    def test_production_names_are_not_test(self) -> None:
        for path in ("src/latest.c", "contest.c", "src/contest/foo.c",
                     "latest_test_results.c", "src/testimony.c"):
            with self.subTest(path=path):
                self.assertEqual(classify_test_path(path), (False, ""))

    def test_configured_patterns_are_audited(self) -> None:
        with mock.patch.dict(os.environ, {"PL_TEST_GLOBS": "*_spec.py, check_*.c"}):
            self.assertEqual(classify_test_path("foo_spec.py"),
                             (True, "glob:*_spec.py"))
            self.assertEqual(classify_test_path("check_foo.c"),
                             (True, "glob:check_*.c"))
            self.assertEqual(classify_test_path("src/foo.c"), (False, ""))
        with mock.patch.dict(os.environ, {"PL_TEST_GLOBS": "src/checks/*.c"}):
            self.assertEqual(classify_test_path("src/checks/foo.c"),
                             (True, "glob:src/checks/*.c"))

    def test_symbol_roles(self) -> None:
        cases = {
            "test_foo": "test",
            "foo_test": "test",
            "FooTest": "test",
            "mock_helper": "mock",
            "helper_mock": "mock",
            "spy_helper": "spy",
            "fixture_conn": "fixture",
            "helper": "unknown",
            "contest": "unknown",
        }
        for name, role in cases.items():
            with self.subTest(name=name):
                kind = "Class" if name.endswith("Test") else "Function"
                self.assertEqual(
                    classify_test_role(name, name, kind, True),
                    (role, "name_pattern" if role == "test"
                     else "name_token" if role in {"mock", "spy", "fixture"}
                     else "unclassified_test_file"),
                )
        self.assertEqual(classify_test_role("helper", "helper", "Function", False),
                         ("production", "file_rule"))


class TestGraphMetadataTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "repo"
        for relative, value in FIXTURE.items():
            write(self.root, relative, value)
        self.database = Path(self.temp.name) / "graph.db"
        full_index(self.root, self.database)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def nodes(self, name: str) -> list[dict]:
        with closing(sqlite3.connect(self.database)) as connection:
            rows = connection.execute(
                "SELECT id, kind, metadata FROM nodes WHERE name=? ORDER BY id",
                (name,)).fetchall()
        return [{"id": row[0], "kind": row[1],
                 "metadata": json.loads(row[2] or "{}")} for row in rows]

    def test_file_and_symbol_metadata(self) -> None:
        with closing(sqlite3.connect(self.database)) as connection:
            files = {}
            for file_id, metadata in connection.execute(
                    "SELECT id, metadata FROM nodes WHERE kind='File'"):
                parsed = json.loads(metadata or "{}")
                files[parsed["relative_path"]] = parsed
        self.assertTrue(files["tests/test_use.c"]["is_test"])
        self.assertEqual(files["tests/test_use.c"]["test_pattern"], "dir:tests")
        self.assertFalse(files["src/helper.c"]["is_test"])
        self.assertFalse(files["contest.c"]["is_test"])
        self.assertFalse(files["src/latest.c"]["is_test"])

        test_mock = self.nodes("test_mock")[0]["metadata"]
        self.assertTrue(test_mock["is_test"])
        self.assertEqual(test_mock["test_role"], "test")
        self.assertEqual(self.nodes("mock_helper")[0]["metadata"]["test_role"], "mock")
        self.assertEqual(self.nodes("spy_helper")[0]["metadata"]["test_role"], "spy")
        helpers = {node["metadata"].get("is_test"): node["metadata"]
                   for node in self.nodes("helper")}
        self.assertEqual(helpers[True]["test_role"], "unknown")
        self.assertEqual(helpers[False]["test_role"], "production")
        self.assertEqual(self.nodes("contest")[0]["metadata"]["test_role"], "production")

    def test_classification_does_not_change_symbol_identity(self) -> None:
        # Symbol ids are derived from path/kind/name/signature, never metadata.
        before = {node["id"] for node in self.nodes("helper")}
        self.assertEqual(len(before), 2)  # production + test definitions

    def test_versions_advance(self) -> None:
        self.assertEqual(CALL_KIND_VERSION, 10)
        self.assertGreaterEqual(PARSER_FACTS_VERSION, 9)


class TestIsolationAndCallersTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "repo"
        for relative, value in FIXTURE.items():
            write(self.root, relative, value)
        self.database = Path(self.temp.name) / "graph.db"
        full_index(self.root, self.database)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def node_id(self, name: str, *, is_test: bool | None = None) -> str:
        with closing(sqlite3.connect(self.database)) as connection:
            rows = connection.execute(
                "SELECT id, metadata FROM nodes WHERE name=?", (name,)).fetchall()
        matches = []
        for node_id, metadata in rows:
            parsed = json.loads(metadata or "{}")
            if is_test is None or bool(parsed.get("is_test")) is is_test:
                matches.append(node_id)
        self.assertEqual(len(matches), 1, (name, is_test, matches))
        return matches[0]

    def callers(self, symbol_id: str, **kwargs) -> dict:
        with GraphQuery(self.database) as query:
            return query.get_callers(symbol_id, **kwargs)

    def test_production_call_does_not_bind_test_symbol(self) -> None:
        with closing(sqlite3.connect(self.database)) as connection:
            row = connection.execute(
                "SELECT status, resolved_symbol_id, candidate_symbols "
                "FROM raw_references WHERE raw_name='mock_helper' "
                "AND owner_symbol_id=?",
                (self.node_id("call_mock"),)).fetchone()
        # #215: the test candidate is never bound, but it is kept as
        # ambiguous evidence instead of a zero-candidate unresolved row.
        self.assertEqual(row[0], "ambiguous")
        self.assertIsNone(row[1])
        self.assertEqual(json.loads(row[2]),
                         [self.node_id("mock_helper", is_test=True)])
        # The default callers answer still attributes no production caller to
        # the mock; the retained candidate is visible with include_ambiguous.
        mock = self.node_id("mock_helper", is_test=True)
        self.assertEqual(
            [item["qualified_name"] for item in self.callers(mock)["data"]], [])
        self.assertEqual(
            [item["caller_qualified_name"]
             for item in self.callers(mock, include_ambiguous=True)["possible_callers"]],
            ["call_mock"])

    def test_production_call_binds_production_not_test_definition(self) -> None:
        with closing(sqlite3.connect(self.database)) as connection:
            resolved = connection.execute(
                "SELECT resolved_symbol_id FROM raw_references "
                "WHERE raw_name='helper' AND owner_symbol_id=?",
                (self.node_id("prod"),)).fetchone()[0]
        self.assertEqual(resolved, self.node_id("helper", is_test=False))

    def test_callers_exclude_test_by_default(self) -> None:
        production_only = self.node_id("prod_only")
        default = self.callers(production_only)
        self.assertEqual([item["qualified_name"] for item in default["data"]],
                         ["prod_use"])
        self.assertEqual(default["test_filter"]["excluded_callers"], 1)
        included = self.callers(production_only, include_test=True)
        self.assertEqual(
            sorted(item["qualified_name"] for item in included["data"]),
            ["prod_use", "test_use"])

    def test_mock_callers_are_visible_only_with_include_test(self) -> None:
        mock = self.node_id("mock_helper", is_test=True)
        self.assertEqual(self.callers(mock)["data"], [])
        included = self.callers(mock, include_test=True)
        self.assertEqual([item["qualified_name"] for item in included["data"]],
                         ["test_mock"])

    def test_cli_exposes_include_test(self) -> None:
        parser = cli.build_parser()
        args = parser.parse_args(["callers", "prod_only", "--include-test"])
        self.assertTrue(args.include_test)


class ScanRepositoryTests(unittest.TestCase):
    def test_source_file_carries_classification(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            write(root, "src/foo.c", "void foo(void) {}\n")
            write(root, "tests/test_foo.c", "void test_foo(void) {}\n")
            by_path = {item.relative_path: item for item in scan_repository(root)}
        self.assertFalse(by_path["src/foo.c"].is_test)
        self.assertTrue(by_path["tests/test_foo.c"].is_test)
        self.assertEqual(by_path["tests/test_foo.c"].test_pattern, "dir:tests")


if __name__ == "__main__":
    unittest.main()
