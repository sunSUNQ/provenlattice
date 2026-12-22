"""#216: defect queries respect the S2 test boundary.

A candidate owned by test code is excluded by default (the same default as
`callers`) and kept with `--include-test`; either way every candidate carries
an `is_test` marker read from the graph fact, and coverage counts what was
excluded. The marker is never re-derived from a path or a name.
"""

import tempfile
import unittest
from pathlib import Path

from provenlattice.defect_query import query_defect_candidates
from provenlattice.graph import full_index
from provenlattice.orchestrator import analyze_scope


def write(root: Path, relative: str, value: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf-8")


PRODUCTION = (
    "#include <stdlib.h>\n"
    "int prod_leak(void) {\n"
    "    char *p = malloc(4);\n"
    "    if (!p) return -1;\n"
    "    *p = 1;\n"
    "    return 0;\n"
    "}\n"
)
TEST = (
    "#include <stdlib.h>\n"
    "int test_leak(void) {\n"
    "    char *q = malloc(8);\n"
    "    if (!q) return -1;\n"
    "    *q = 2;\n"
    "    return 0;\n"
    "}\n"
)


class DefectTestBoundaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "repo"
        self.database = Path(self.temp.name) / "graph.db"
        write(self.root, "src/api.c", PRODUCTION)
        write(self.root, "tests/test_api.c", TEST)
        full_index(self.root, self.database)
        analyze_scope(self.root, "src", ("defect",), database=self.database)
        analyze_scope(self.root, "tests", ("defect",), database=self.database)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _query(self, **kwargs) -> dict:
        return query_defect_candidates(
            self.root, category="memory", database=self.database,
            max_candidates=50, **kwargs)

    def _files(self, env: dict) -> list[str]:
        return sorted(
            (candidate.get("source_evidence") or ["?"])[0].split(":")[0]
            for candidate in env["candidates"])

    def test_default_excludes_test_candidates(self) -> None:
        env = self._query()
        self.assertEqual(env["status"], "available")
        self.assertEqual(self._files(env), ["src/api.c"])
        self.assertTrue(all(c["is_test"] is False for c in env["candidates"]))
        coverage = env["coverage"]
        self.assertGreaterEqual(coverage["test_candidates_total"], 1)
        self.assertGreaterEqual(coverage["test_candidates_excluded"], 1)
        self.assertFalse(coverage["include_test"])

    def test_include_test_keeps_and_marks_them(self) -> None:
        env = self._query(include_test=True)
        self.assertEqual(self._files(env), ["src/api.c", "tests/test_api.c"])
        marked = {c["is_test"] for c in env["candidates"]}
        self.assertEqual(marked, {True, False})
        self.assertEqual(env["coverage"]["test_candidates_excluded"], 0)
        self.assertTrue(env["coverage"]["include_test"])

    def test_candidate_count_and_semantics_are_unchanged(self) -> None:
        default = self._query()
        included = self._query(include_test=True)
        self.assertEqual(
            len(included["candidates"]) - len(default["candidates"]),
            default["coverage"]["test_candidates_excluded"])
        for candidate in default["candidates"]:
            self.assertIn(candidate["resolution_status"],
                          ("resolved", "ambiguous", "unresolved"))
            self.assertNotIn("verified", candidate)

    def test_production_only_repo_is_unaffected(self) -> None:
        root = Path(self.temp.name) / "prod_only"
        database = Path(self.temp.name) / "prod_only.db"
        write(root, "src/api.c", PRODUCTION)
        full_index(root, database)
        analyze_scope(root, "src", ("defect",), database=database)
        env = query_defect_candidates(
            root, category="memory", database=database, max_candidates=50)
        self.assertEqual(self._files(env), ["src/api.c"])
        self.assertEqual(env["coverage"]["test_candidates_total"], 0)
        self.assertEqual(env["coverage"]["test_candidates_excluded"], 0)


if __name__ == "__main__":
    unittest.main()
