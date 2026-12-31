"""#215: a production reference whose only candidates are test code keeps them.

A repository-wide filename rule can classify a production file such as
`src/test_helpers.c` as test code. The S2 boundary then filters its symbol out
of every production call site, and the reference used to collapse to a
zero-candidate `unresolved` row -- silently dropping every caller. The
reference must keep the test candidates as ambiguous evidence (never bound, no
CALLS edge) so the callers stay visible, and `PL_TEST_EXCLUDE` lets a
repository opt a path out of test classification.
"""

import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from provenlattice.graph import full_index
from provenlattice.query import GraphQuery
from provenlattice.resolver import CALL_KIND_VERSION
from provenlattice.scanner import classify_test_path


def write(root: Path, relative: str, value: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf-8")


class TestCandidatesOnlyTests(unittest.TestCase):
    FILES = {
        "src/test_helpers.c": "int helper(void) { return 1; }\n",
        "src/main.c": "int main(void) { return helper(); }\n",
    }

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "repo"
        for relative, value in self.FILES.items():
            write(self.root, relative, value)
        self.database = Path(self.temp.name) / "graph.db"
        full_index(self.root, self.database)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _call_row(self) -> sqlite3.Row:
        with closing(sqlite3.connect(self.database)) as connection:
            connection.row_factory = sqlite3.Row
            return connection.execute(
                "SELECT status, resolution_strategy, candidate_symbols, "
                "resolved_symbol_id FROM raw_references "
                "WHERE reference_type='CALLS'").fetchone()

    def test_reference_keeps_test_candidates_as_ambiguous(self) -> None:
        row = self._call_row()
        self.assertEqual(row["status"], "ambiguous")
        self.assertEqual(row["resolution_strategy"], "test_candidates_only")
        self.assertTrue(json.loads(row["candidate_symbols"]))
        self.assertIsNone(row["resolved_symbol_id"])

    def test_no_call_edge_is_created(self) -> None:
        with closing(sqlite3.connect(self.database)) as connection:
            count = connection.execute(
                "SELECT COUNT(*) FROM edges WHERE type='CALLS'").fetchone()[0]
        self.assertEqual(count, 0)

    def test_callers_stay_visible_as_possible_callers(self) -> None:
        """The default answer keeps the S2 contract; nothing is lost any more.

        A production source never binds a test symbol, so the default callers
        answer stays empty. The retained ambiguous candidate makes the caller
        reachable through `include_ambiguous` instead of vanishing.
        """
        with GraphQuery(self.database) as query:
            rows = query.view.query(
                "Node", "SELECT * FROM nodes WHERE name='helper'", (),
                lambda row: row.get("name") == "helper")
            self.assertEqual(len(rows), 1)
            node_id = str(rows[0]["id"])
            self.assertEqual(query.get_callers(node_id)["data"], [])
            by_id = query.get_callers(node_id, include_ambiguous=True)
            self.assertEqual(
                [item["caller_qualified_name"]
                 for item in by_id["possible_callers"]], ["main"])
            by_name = query.get_callers("helper", include_ambiguous=True)
            self.assertEqual(
                [item["caller_qualified_name"]
                 for item in by_name["possible_callers"]], ["main"])

    def test_call_kind_version_is_bumped(self) -> None:
        self.assertEqual(CALL_KIND_VERSION, 10)


class TestSourceStillBindsProductionTests(unittest.TestCase):
    """The boundary is unchanged for the ordinary shapes."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "repo"
        self.database = Path(self.temp.name) / "graph.db"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_production_caller_binds_production_definition(self) -> None:
        # A unique by-name candidate binds; a same-file prototype or a `.h`
        # declaration would demote the call to ambiguous by design.
        write(self.root, "src/api.c", "int compute(int x) { return x; }\n")
        write(self.root, "src/main.c",
              "int main(void) { return compute(1); }\n")
        full_index(self.root, self.database)
        with closing(sqlite3.connect(self.database)) as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute(
                "SELECT status, resolved_symbol_id FROM raw_references "
                "WHERE reference_type='CALLS'").fetchone()
        self.assertEqual(row["status"], "resolved")
        self.assertIsNotNone(row["resolved_symbol_id"])

    def test_test_source_may_bind_production(self) -> None:
        write(self.root, "src/api.c", "int compute(int x) { return x; }\n")
        write(self.root, "tests/test_api.c",
              "int compute(int);\nint test_run(void) { return compute(1); }\n")
        full_index(self.root, self.database)
        with closing(sqlite3.connect(self.database)) as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute(
                "SELECT status FROM raw_references "
                "WHERE reference_type='CALLS'").fetchone()
        self.assertEqual(row["status"], "resolved")


class ExcludePatternTests(unittest.TestCase):
    def test_exclude_wins_over_filename_rule(self) -> None:
        with patch.dict(os.environ, {"PL_TEST_EXCLUDE": "src/test_*.c"}):
            self.assertEqual(classify_test_path("src/test_helpers.c"), (False, ""))
            # an unrelated test path is untouched
            self.assertEqual(classify_test_path("tests/test_api.c")[0], True)

    def test_without_exclude_the_rule_still_applies(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PL_TEST_EXCLUDE", None)
            self.assertEqual(classify_test_path("src/test_helpers.c")[0], True)

    def test_existing_antiexamples_still_hold(self) -> None:
        self.assertEqual(classify_test_path("src/contest.c"), (False, ""))
        self.assertEqual(classify_test_path("src/latest.c"), (False, ""))
        self.assertEqual(classify_test_path("src/contest/foo.c"), (False, ""))


if __name__ == "__main__":
    unittest.main()
