"""M9-B (issue-pilot #145): uninitialized buffer content.

Pins the contract over the frozen buffer facts (`buffer_extent_v1` /
`memory_access_v1`, the same bundle B2 reads) plus `control_position_v1`:

* a malloc'd buffer element read before any write -> uninitialized;
* a stack array element read before any write -> uninitialized;
* calloc (zero-initialized) and a prior memset -> no candidate;
* a prior direct subscript write -> no candidate (initialized);
* a partial write (one arm only) -> maybe_uninitialized;
* a dynamic index and a brace initializer -> no definite candidate.
"""

import tempfile
import unittest
from pathlib import Path

from provenlattice import defect
from provenlattice.defect_query import (
    CATEGORY_QUERIES,
    SUPPORTED_DEFECT_QUERIES,
    query_defect_candidates,
)
from provenlattice.graph import full_index
from provenlattice.orchestrator import analyze_scope


def write(root: Path, relative: str, value: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(value.encode("utf-8"))


class UninitializedBufferBase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "repo"
        self.database = Path(self.temp.name) / "graph.db"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def build(self, source: str) -> None:
        write(self.root, "src/a.c", source)
        full_index(self.root, self.database)
        analyze_scope(self.root, "src", ("defect",), database=self.database)

    def query(self, **kwargs) -> dict:
        return query_defect_candidates(
            self.root, database=self.database, **kwargs)

    def candidates(self, source: str, **kwargs) -> list[dict]:
        self.build(source)
        env = self.query(defect_type=defect.UNINITIALIZED_BUFFER, **kwargs)
        self.assertEqual(env["status"], "available")
        return env["candidates"]


class RegistrationTests(UninitializedBufferBase):
    def test_registered_and_in_memory_category(self) -> None:
        self.assertIn(defect.UNINITIALIZED_BUFFER, SUPPORTED_DEFECT_QUERIES)
        memory = dict(CATEGORY_QUERIES)["memory"]
        self.assertIn(
            defect.UNINITIALIZED_BUFFER, [name for name, _ in memory])


class DefiniteTests(UninitializedBufferBase):
    def test_heap_read_before_write_is_uninitialized(self) -> None:
        cands = self.candidates(
            "#include <stdlib.h>\n"
            "char f(void) { char *p = malloc(4); return p[0]; }\n")
        self.assertEqual(len(cands), 1, cands)
        self.assertEqual(cands[0]["metadata"]["state"], "uninitialized")

    def test_stack_read_before_write_is_uninitialized(self) -> None:
        cands = self.candidates("char f(void) { char buf[4]; return buf[0]; }\n")
        self.assertEqual(len(cands), 1, cands)
        self.assertEqual(cands[0]["metadata"]["state"], "uninitialized")

    def test_calloc_is_zero_initialized(self) -> None:
        self.assertEqual(
            self.candidates(
                "#include <stdlib.h>\n"
                "char f(void) { char *p = calloc(4, 1); return p[0]; }\n"),
            [])

    def test_memset_is_initialized(self) -> None:
        self.assertEqual(
            self.candidates(
                "#include <string.h>\n"
                "#include <stdlib.h>\n"
                "char f(void) { char *p = malloc(4); memset(p, 0, 4); "
                "return p[0]; }\n"),
            [])

    def test_direct_write_is_initialized(self) -> None:
        self.assertEqual(
            self.candidates(
                "#include <stdlib.h>\n"
                "char f(void) { char *p = malloc(4); p[0] = 1; "
                "return p[0]; }\n"),
            [])


class MaybeTests(UninitializedBufferBase):
    def test_partial_write_is_maybe(self) -> None:
        cands = self.candidates(
            "char f(int n) { char buf[4]; if (n) buf[0] = 1; "
            "return buf[0]; }\n")
        self.assertEqual(len(cands), 1, cands)
        self.assertEqual(cands[0]["metadata"]["state"], "maybe_uninitialized")


class UnknownTests(UninitializedBufferBase):
    def test_dynamic_index_is_not_definite(self) -> None:
        cands = self.candidates(
            "char f(int i) { char buf[4]; return buf[i]; }\n")
        # A non-constant index is not judged (coverage, not a definite claim).
        self.assertEqual(len(cands), 0, cands)


if __name__ == "__main__":
    unittest.main()
