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


def leak(name: str) -> str:
    return (
        f"int {name}(void) {{\n"
        "    char *p = malloc(4);\n"
        "    if (!p) return -1;\n"
        "    *p = 1;\n"
        "    return 0;\n"
        "}\n"
    )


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


class TestBoundaryBeforeTruncationTests(unittest.TestCase):
    """Review of PR #187: the test boundary must run before the family cut."""

    def test_default_window_is_not_consumed_by_test_candidates(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "repo"
            write(root, "src/api.c", "#include <stdlib.h>\n" + leak("prod_a"))
            write(root, "tests/test_api.c", (
                "#include <stdlib.h>\n"
                + "".join(leak(f"test_leak_{i}") for i in range(25))))
            database = Path(temporary) / "graph.db"
            full_index(root, database, repository_id_override="repo:probe0002")
            analyze_scope(root, "src", ("defect",), database=database)
            analyze_scope(root, "tests", ("defect",), database=database)

            env = query_defect_candidates(
                root, category="memory", database=database)
            self.assertEqual(env["status"], "available")
            self.assertEqual(
                [c["subject"]["method"] for c in env["candidates"]],
                ["prod_a"])
            self.assertEqual(env["coverage"]["test_candidates_total"], 25)
            self.assertEqual(env["coverage"]["test_candidates_excluded"], 25)
            self.assertEqual(env["coverage"]["max_candidates"], 20)
            # 25 test candidates were excluded before the budget cut; the one
            # production candidate fits, so nothing production was truncated.
            self.assertFalse(env["truncated"])
            self.assertEqual(
                len(env["mechanism_facts"]["resource_lifetime"]), 1)

            small = query_defect_candidates(
                root, category="memory", database=database, max_candidates=3)
            self.assertEqual(
                [c["subject"]["method"] for c in small["candidates"]],
                ["prod_a"])
            self.assertFalse(small["truncated"])

            single = query_defect_candidates(
                root, defect_type="resource_lifetime", database=database)
            self.assertEqual(
                [c["subject"]["method"] for c in single["candidates"]],
                ["prod_a"])
            self.assertEqual(single["coverage"]["test_candidates_total"], 25)
            self.assertEqual(single["coverage"]["test_candidates_excluded"], 25)


class TestMaxCandidatesContractTests(unittest.TestCase):
    """Review round 2 of PR #187: the test boundary must not widen the
    caller-facing budget. ``mechanism_facts``, ``suppressed`` and
    ``truncated`` keep the base ``max_candidates`` contract."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "repo"
        self.database = Path(self.temp.name) / "graph.db"
        write(self.root, "src/api.c", "#include <stdlib.h>\n"
              + "".join(leak(f"prod_leak_{i}") for i in range(10)))
        full_index(self.root, self.database)
        analyze_scope(self.root, "src", ("defect",), database=self.database)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_mechanism_facts_and_truncated_follow_max_candidates(self) -> None:
        env = query_defect_candidates(
            self.root, category="memory", max_candidates=3,
            database=self.database)
        self.assertEqual(env["status"], "available")
        self.assertEqual(len(env["candidates"]), 3)
        self.assertEqual(len(env["mechanism_facts"]["resource_lifetime"]), 3)
        self.assertTrue(env["truncated"])
        self.assertEqual(env["coverage"]["max_candidates"], 3)

        all_env = query_defect_candidates(
            self.root, defect_type="all", max_candidates=3,
            database=self.database)
        self.assertEqual(len(all_env["candidates"]), 3)
        self.assertEqual(
            len(all_env["mechanism_facts"]["resource_lifetime"]), 3)
        self.assertTrue(all_env["truncated"])

    def test_suppressed_stays_bounded_and_gate_keeps_truncated(self) -> None:
        env = query_defect_candidates(
            self.root, category="memory", max_candidates=3,
            confidence_gate=0.99, database=self.database)
        self.assertEqual(env["candidates"], [])
        self.assertEqual(env["suppressed_count"], 3)
        self.assertLessEqual(env["suppressed_count"], 3)
        self.assertEqual(env["mechanism_facts"]["resource_lifetime"], [])
        self.assertTrue(env["truncated"])

    def test_include_test_keeps_the_base_max_candidates_contract(self) -> None:
        root = Path(self.temp.name) / "mixed"
        database = Path(self.temp.name) / "mixed.db"
        write(root, "src/api.c", "#include <stdlib.h>\n" + leak("prod_a"))
        write(root, "tests/test_api.c", "#include <stdlib.h>\n"
              + "".join(leak(f"test_leak_{i}") for i in range(25)))
        full_index(root, database, repository_id_override="repo:probe0002")
        analyze_scope(root, "src", ("defect",), database=database)
        analyze_scope(root, "tests", ("defect",), database=database)
        env = query_defect_candidates(
            root, category="memory", max_candidates=20,
            include_test=True, database=database)
        self.assertEqual(len(env["candidates"]), 20)
        self.assertEqual(
            len(env["mechanism_facts"]["resource_lifetime"]), 20)
        self.assertTrue(env["truncated"])
        self.assertEqual(env["coverage"]["test_candidates_excluded"], 0)


if __name__ == "__main__":
    unittest.main()
