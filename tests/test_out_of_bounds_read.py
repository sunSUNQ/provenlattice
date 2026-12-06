"""B3 out_of_bounds_read (M7) over the frozen #82/#94 facts.

The query is a pure reader: every fixture below exercises facts the sparse-CFG
producer already published (`buffer_extent_v1`, `memory_access_v1`). No test
asserts on source text parsing, and none hardcodes a benchmark identity.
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


MEMORY_SOURCE_MATRIX = r"""
#include <stdlib.h>
#include <string.h>
void heap_source(void) {
    char *src = malloc(4);
    char *dst = malloc(8);
    memcpy(dst, src, 8);
}
void declared_source(void) {
    char src[4];
    char dst[8];
    memcpy(dst, src, 8);
}
void compare_source(void) {
    char *p = malloc(4);
    memcmp(p, "x", 8);
}
void chr_source(void) {
    char *p = malloc(4);
    memchr(p, 'x', 8);
}
void valid_source(void) {
    char *src = malloc(4);
    char *dst = malloc(8);
    memcpy(dst, src, 4);
}
void dynamic_source(void) {
    char *src = malloc(4);
    char *dst = malloc(8);
    int n = 8;
    memcpy(dst, src, n);
}
void literal_source(void) {
    char *dst = malloc(8);
    memcpy(dst, "abc", 8);
}
"""

STRLEN_NOT_MODELED = r"""
#include <stdlib.h>
#include <string.h>
void touch(void) {
    char *p = malloc(4);
    unsigned long n = strlen(p);
    (void)n;
}
"""

DECLARED_READ = r"""
void touch(void) {
    char buf[4];
    char v = buf[4];
    (void)v;
}
"""

DECLARED_NEG = r"""
void touch(void) {
    int a[4];
    int v = a[-1];
    (void)v;
}
"""

BOUNDS_MATRIX = r"""
void touch(void) {
    char buf[4];
    int a[4];
    int i = 0;
    char v0 = buf[0];
    char v3 = buf[3];
    int vi = a[i];
    int vn = a[-1];
    (void)v0;
    (void)v3;
    (void)vi;
    (void)vn;
}
"""

HEAP = r"""
#include <stdlib.h>
void char_heap(void) {
    char *p = malloc(4);
    char v = p[4];
    (void)v;
}
void int_heap(void) {
    int *q = malloc(16);
    int w = q[5];
    (void)w;
}
"""

CHAR_VARIANTS = r"""
#include <stdlib.h>
void signed_char_heap(void) {
    signed char *p = malloc(4);
    signed char v = p[4];
    (void)v;
}
void unsigned_char_heap(void) {
    unsigned char *p = malloc(4);
    unsigned char v = p[4];
    (void)v;
}
"""

POINTER_OFFSET = r"""
#include <stdlib.h>
void heap(void) {
    char *p = malloc(4);
    char v = *(p + 4);
    (void)v;
}
void declared(void) {
    char buf[4];
    char w = *(buf - 1);
    (void)w;
}
"""

DIRECTIONS = r"""
void touch(void) {
    char buf[4];
    int a[4];
    buf[4] = 0;
    a[4] += 1;
    char v = buf[4];
    (void)v;
}
"""

MEMORY_API = r"""
#include <string.h>
void over(void) {
    char dst[4];
    memset(dst, 0, 8);
}
"""

UNEVALUATED = r"""
void touch(void) {
    char buf[4];
    int a = (int)sizeof(buf[4]);
    char *p = &buf[4];
    (void)a;
    (void)p;
}
"""

ARROW = r"""
struct S { int x; };
int touch(void) {
    struct S *a[4];
    return a[4]->x;
}
"""

PTR_COMPARE = r"""
#include <stdlib.h>
int touch(void) {
    char *p = malloc(4);
    char *q = malloc(4);
    return p > q;
}
"""

INTERVENING_RELEASE = r"""
#include <stdlib.h>
void touch(void) {
    char *p = malloc(4);
    free(p);
    char v = p[4];
    (void)v;
}
"""

REALLOCATION = r"""
#include <stdlib.h>
void touch(void) {
    char *p = malloc(4);
    p = malloc(8);
    char v = p[4];
    char w = p[8];
    (void)v;
    (void)w;
}
"""

CONTROL_DISJOINT = r"""
#include <stdlib.h>
void touch(int c) {
    char *p;
    if (c) { p = malloc(4); return; }
    char v = p[4];
    (void)v;
}
"""

UNKNOWN_POINTER = r"""
void touch(char *p) {
    char v = p[4];
    (void)v;
}
"""

REBINDING = r"""
#include <stdlib.h>
void touch(char *q) {
    char *p = malloc(4);
    p = q;
    char v = p[4];
    (void)v;
}
"""

SHADOWED = r"""
#include <stdlib.h>
void touch(int c) {
    char *p = malloc(4);
    if (c) { char *p = malloc(8); char v = p[4]; (void)v; }
    char w = p[4];
    (void)w;
}
"""

BUDGETED_PATH = r"""
#include <stdlib.h>
void sink(void) { }
void touch(void) {
    char *p = malloc(4);
    sink();
    sink();
    char v = p[4];
    (void)v;
}
"""

DYNAMIC_ALLOCATION = r"""
#include <stdlib.h>
void touch(int n) {
    char *p = malloc(n);
    char v = p[4];
    (void)v;
}
"""

VLA_MULTIDIM = r"""
void touch(int n) {
    char a[n];
    char v = a[4];
    char b[2][4];
    char w = b[1][4];
    (void)v;
    (void)w;
}
"""

READ_AFTER_WRITE = r"""
#include <stdlib.h>
void touch(void) {
    char *p = malloc(4);
    p[0] = 0;
    char v = p[4];
    (void)v;
}
"""

BRANCH_ALLOCATION = r"""
#include <stdlib.h>
void touch(int c) {
    char *p = malloc(4);
    if (c) { p = malloc(8); }
    char v = p[4];
    (void)v;
}
"""

CROSS_TU_A = r"""
#include <stdlib.h>
static void f(void) {
    char *p = malloc(4);
    char v = p[4];
    (void)v;
}
"""

CROSS_TU_B = r"""
#include <stdlib.h>
static void f(void) {
    char *p = malloc(8);
    char v = p[4];
    (void)v;
}
"""

# `posix_memalign` is an out-parameter allocator: its ALLOC fact carries only
# the plain token, so the scope is inferred from declaration anchors. A
# shadowed release of the outer `p` must not anchor the inner allocation to
# the released outer declaration (#157 shared-core fix).
SHADOW_RELEASE_OUT_PARAM = r"""
#include <stdlib.h>
void touch(void) {
    char *p;
    posix_memalign((void **)&p, 8, 4);
    free(p);
    {
        char *p;
        posix_memalign((void **)&p, 8, 8);
        char v = p[4];
        (void)v;
    }
}
"""

SHADOW_RELEASE_OUT_PARAM_OOB = r"""
#include <stdlib.h>
void touch(void) {
    char *p;
    posix_memalign((void **)&p, 8, 4);
    free(p);
    {
        char *p;
        posix_memalign((void **)&p, 8, 8);
        char v = p[8];
        (void)v;
    }
}
"""


NEW_ARRAY_READ = r"""
void char_new(void) {
    char *p = new char[4];
    char v = p[4];
    (void)v;
}
void char_new_valid(void) {
    char *p = new char[4];
    char v = p[3];
    (void)v;
}
void char_new_dynamic(int n) {
    char *p = new char[n];
    char v = p[4];
    (void)v;
}
void int_new(void) {
    int *p = new int[4];
    int v = p[5];
    (void)v;
}
"""

POINTER_OFFSET_FOLD = r"""
#include <stdlib.h>
void folded(void) {
    char *p = malloc(4);
    char v = *(p + 2 + 2);
    (void)v;
}
void cast_base(void) {
    char *p = malloc(4);
    char v = *((char *)p + 4);
    (void)v;
}
void dynamic_chain(int i) {
    char *p = malloc(4);
    char v = *(p + 2 + i);
    (void)v;
}
"""

POINTER_OFFSET_READ_CHAINS = r"""
#include <stdlib.h>
void self_offset(void) {
    char *p = malloc(4);
    p += 4;
    char v = p[0];
    (void)v;
}
void self_offset_valid(void) {
    char *p = malloc(4);
    p += 2;
    char v = p[1];
    (void)v;
}
void self_offset_negative(void) {
    char *p = malloc(4);
    p -= 1;
    char v = p[0];
    (void)v;
}
void alias_offset(void) {
    char *p = malloc(4);
    char *q = p + 1;
    char v = q[3];
    (void)v;
}
void alias_offset_valid(void) {
    char *p = malloc(4);
    char *q = p + 1;
    char v = q[2];
    (void)v;
}
void alias_assignment(void) {
    char *p = malloc(4);
    char *q;
    q = p + 3;
    char v = q[1];
    (void)v;
}
void declared_alias(void) {
    char a[4];
    char *q = a + 1;
    char v = q[3];
    (void)v;
}
void chain(void) {
    char *p = malloc(4);
    p += 2;
    char *q = p + 1;
    char v = q[1];
    (void)v;
}
void alias_then_base_shift(void) {
    char *p = malloc(4);
    char *q = p + 1;
    p += 1;
    char v = q[3];
    (void)v;
}
void dynamic_offset(int i) {
    char *p = malloc(4);
    p += i;
    char v = p[0];
    (void)v;
}
void conditional_offset(int c) {
    char *p = malloc(4);
    if (c) { p += 4; }
    char v = p[0];
    (void)v;
}
void cross_type_offset(void) {
    char *p = malloc(4);
    int *q = p;
    int v = q[0];
    (void)v;
}
"""

DYNAMIC_AMBIGUOUS_SOURCE = r"""
#include <stdlib.h>
#include <string.h>
void touch(int n) {
    char *src = malloc(8);
    { char *src; }
    posix_memalign((void **)&src, 8, n);
    char dst[16];
    memcpy(dst, src, 8);
}
"""


class OutOfBoundsReadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "repo"
        self.database = Path(self.temp.name) / "graph.db"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def build(self, body: str, name: str = "src/t.c") -> None:
        write(self.root, name, body)
        full_index(self.root, self.database)
        analyze_scope(self.root, "src", ("defect",), database=self.database)

    def query(self, defect_type: str = "out_of_bounds_read", **kwargs) -> dict:
        return query_defect_candidates(
            self.root, defect_type=defect_type, database=self.database, **kwargs)

    def candidates(self, defect_type: str = "out_of_bounds_read") -> list[dict]:
        env = self.query(defect_type)
        self.assertEqual(env["status"], "available", env.get("reason"))
        return [
            candidate for candidate in env["candidates"]
            if candidate["query"] == "out_of_bounds_read"
        ]

    def test_declared_array_read_is_a_candidate(self) -> None:
        self.build(DECLARED_READ)
        candidates = self.candidates()
        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        self.assertEqual(candidate["defect_key"], "oob_read")
        self.assertEqual(candidate["query"], "out_of_bounds_read")
        self.assertEqual(candidate["resolution_status"], "resolved")
        self.assertEqual(candidate["confidence"], 0.5)
        self.assertEqual(candidate["metadata"]["facets"], ["M7"])
        self.assertEqual(candidate["metadata"]["index"], 4)
        self.assertEqual(candidate["metadata"]["extent"], 4)
        self.assertEqual(candidate["metadata"]["unit"], "elements")
        self.assertEqual(candidate["metadata"]["access"], "READ")
        self.assertEqual(candidate["metadata"]["access_kind"], "subscript")
        self.assertEqual(candidate["subject"]["name"], "buf")
        self.assertEqual(candidate["subject"]["kind"], "buffer_object")
        self.assertTrue(candidate["evidence_id"].startswith("E-DEFECT-"))
        self.assertTrue(candidate["source_evidence"])
        fact_kinds = [fact.get("kind") for fact in candidate["facts"]]
        self.assertIn("buffer_extent", fact_kinds)
        self.assertTrue(any(fact.get("access") == "READ"
                            for fact in candidate["facts"]))

    def test_negative_and_valid_declared_reads(self) -> None:
        self.build(BOUNDS_MATRIX)
        env = self.query()
        candidates = [c for c in env["candidates"]
                      if c["query"] == "out_of_bounds_read"]
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["metadata"]["index"], -1)
        self.assertEqual(candidates[0]["metadata"]["extent"], 4)
        exclusions = env["coverage"]["exclusions"]
        self.assertGreaterEqual(exclusions.get("valid", 0), 2)
        self.assertGreaterEqual(exclusions.get("dynamic_index", 0), 1)

    def test_heap_char_read_is_a_candidate(self) -> None:
        self.build(HEAP)
        env = self.query()
        candidates = [c for c in env["candidates"]
                      if c["query"] == "out_of_bounds_read"]
        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        self.assertEqual(candidate["subject"]["name"], "p")
        self.assertEqual(candidate["metadata"]["facets"], ["M7"])
        self.assertTrue(candidate["metadata"]["allocation_point"])
        self.assertEqual(candidate["metadata"]["reach"], "reachable")
        self.assertEqual(candidate["metadata"]["unit"], "bytes")
        self.assertEqual(candidate["metadata"]["index"], 4)
        self.assertEqual(candidate["metadata"]["extent"], 4)
        self.assertGreaterEqual(
            env["coverage"]["exclusions"].get("unit_mismatch", 0), 1)

    def test_signed_and_unsigned_char_heap_reads_are_candidates(self) -> None:
        self.build(CHAR_VARIANTS)
        candidates = self.candidates()
        self.assertEqual(len(candidates), 2)
        self.assertEqual({c["metadata"]["unit"] for c in candidates}, {"bytes"})
        self.assertTrue(all(c["resolution_status"] == "resolved"
                            for c in candidates))

    def test_pointer_offset_reads_are_candidates(self) -> None:
        self.build(POINTER_OFFSET)
        candidates = self.candidates()
        self.assertEqual(len(candidates), 2)
        self.assertEqual({c["metadata"]["access_kind"] for c in candidates},
                         {"pointer_offset"})
        self.assertEqual({c["metadata"]["index"] for c in candidates},
                         {4, -1})

    def test_only_read_direction_is_judged(self) -> None:
        self.build(DIRECTIONS)
        env = self.query()
        b3 = [c for c in env["candidates"]
              if c["query"] == "out_of_bounds_read"]
        self.assertEqual(len(b3), 1)
        self.assertEqual(b3[0]["metadata"]["access"], "READ")
        exclusions = env["coverage"]["exclusions"]
        self.assertGreaterEqual(exclusions.get("write_direction", 0), 2)
        write_env = self.query("out_of_bounds_write")
        b2 = [c for c in write_env["candidates"]
              if c["query"] == "out_of_bounds_write"]
        self.assertEqual(len(b2), 2)
        self.assertEqual(
            {c["metadata"]["access"] for c in b2},
            {"WRITE", "READ_MODIFY_WRITE"})

    def test_memory_api_is_not_judged(self) -> None:
        self.build(MEMORY_API)
        env = self.query()
        self.assertEqual(
            [c for c in env["candidates"]
             if c["query"] == "out_of_bounds_read"], [])
        self.assertGreaterEqual(
            env["coverage"]["exclusions"].get("write_direction", 0), 1)
        self.assertGreaterEqual(
            env["coverage"]["population"].get("memory_length_calls", 0), 1)
        write_env = self.query("out_of_bounds_write")
        self.assertEqual(
            len([c for c in write_env["candidates"]
                 if c["query"] == "out_of_bounds_write"]), 1)

    def test_unevaluated_and_address_of_are_not_accesses(self) -> None:
        self.build(UNEVALUATED)
        env = self.query()
        self.assertEqual(
            [c for c in env["candidates"]
             if c["query"] == "out_of_bounds_read"], [])
        self.assertEqual(
            env["coverage"]["population"].get("memory_access_points"), 0)

    def test_arrow_pointer_read_is_not_an_array_read_candidate(self) -> None:
        self.build(ARROW)
        env = self.query()
        self.assertEqual(
            [c for c in env["candidates"]
             if c["query"] == "out_of_bounds_read"], [])

    def test_pointer_comparison_is_not_an_access(self) -> None:
        self.build(PTR_COMPARE)
        env = self.query()
        self.assertEqual(
            [c for c in env["candidates"]
             if c["query"] == "out_of_bounds_read"], [])
        self.assertEqual(
            env["coverage"]["population"].get("memory_access_points"), 0)

    def test_intervening_release_defers_to_uaf(self) -> None:
        self.build(INTERVENING_RELEASE)
        env = self.query()
        self.assertEqual(
            [c for c in env["candidates"]
             if c["query"] == "out_of_bounds_read"], [])
        self.assertGreaterEqual(
            env["coverage"]["exclusions"].get("intervening_release", 0), 1)

    def test_reallocation_uses_the_latest_extent(self) -> None:
        self.build(REALLOCATION)
        env = self.query()
        candidates = [c for c in env["candidates"]
                      if c["query"] == "out_of_bounds_read"]
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["metadata"]["index"], 8)
        self.assertEqual(candidates[0]["metadata"]["extent"], 8)
        self.assertGreaterEqual(
            env["coverage"]["exclusions"].get("valid", 0), 1)

    def test_control_disjoint_allocation_is_not_judged(self) -> None:
        self.build(CONTROL_DISJOINT)
        env = self.query()
        self.assertEqual(
            [c for c in env["candidates"]
             if c["query"] == "out_of_bounds_read"], [])
        self.assertGreaterEqual(
            env["coverage"]["exclusions"].get("control_disjoint", 0), 1)

    def test_unknown_pointer_is_no_join(self) -> None:
        self.build(UNKNOWN_POINTER)
        env = self.query()
        self.assertEqual(
            [c for c in env["candidates"]
             if c["query"] == "out_of_bounds_read"], [])
        self.assertGreaterEqual(
            env["coverage"]["exclusions"].get("no_join", 0), 1)

    def test_rebinding_is_not_judged(self) -> None:
        self.build(REBINDING)
        env = self.query()
        self.assertEqual(
            [c for c in env["candidates"]
             if c["query"] == "out_of_bounds_read"], [])
        self.assertGreaterEqual(
            env["coverage"]["exclusions"].get("reassigned", 0), 1)

    def test_shadowed_pointers_do_not_share_extents(self) -> None:
        self.build(SHADOWED)
        env = self.query()
        candidates = [c for c in env["candidates"]
                      if c["query"] == "out_of_bounds_read"]
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["metadata"]["extent"], 4)
        self.assertGreaterEqual(
            env["coverage"]["exclusions"].get("valid", 0), 1)

    def test_out_param_shadow_release_does_not_inherit_the_released_scope(self) -> None:
        # #157 fixed the shared B2/B3 scope anchor: the inner 8-byte
        # allocation no longer joins the released outer 4-byte one, so the
        # in-bounds `p[4]` read must not produce a candidate.
        self.build(SHADOW_RELEASE_OUT_PARAM)
        env = self.query(confidence_gate=None)
        self.assertEqual(
            [c for c in env["candidates"]
             if c["query"] == "out_of_bounds_read"], [])
        self.assertGreaterEqual(
            env["coverage"]["exclusions"].get("valid", 0), 1)

    def test_out_param_shadow_release_keeps_the_inner_read_extent(self) -> None:
        # The same scope bug reported the true inner OOB read against the
        # outer extent 4; it must use the inner extent 8.
        self.build(SHADOW_RELEASE_OUT_PARAM_OOB)
        candidates = self.candidates()
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["resolution_status"], "resolved")
        self.assertEqual(candidates[0]["metadata"]["index"], 8)
        self.assertEqual(candidates[0]["metadata"]["extent"], 8)

    def test_path_budget_downgrades_reachability(self) -> None:
        self.build(BUDGETED_PATH)
        constrained = self.query(max_hops=1, max_paths=1)
        limited = [c for c in constrained["candidates"]
                   if c["query"] == "out_of_bounds_read"]
        self.assertEqual(len(limited), 1)
        self.assertEqual(limited[0]["resolution_status"], "ambiguous")
        self.assertEqual(limited[0]["metadata"]["reach"], "unknown")
        self.assertEqual(limited[0]["paths"], [])
        self.assertTrue(any("budget" in item
                            for item in limited[0]["missing_evidence"]))
        unrestricted = [c for c in self.query()["candidates"]
                        if c["query"] == "out_of_bounds_read"]
        self.assertEqual(len(unrestricted), 1)
        self.assertEqual(unrestricted[0]["resolution_status"], "resolved")
        self.assertTrue(unrestricted[0]["paths"])

    def test_dynamic_allocation_is_unknown_extent(self) -> None:
        self.build(DYNAMIC_ALLOCATION)
        env = self.query()
        self.assertEqual(
            [c for c in env["candidates"]
             if c["query"] == "out_of_bounds_read"], [])
        self.assertGreaterEqual(
            env["coverage"]["exclusions"].get("unknown_extent", 0), 1)

    def test_vla_and_multidimensional_are_not_judged(self) -> None:
        self.build(VLA_MULTIDIM)
        env = self.query()
        self.assertEqual(
            [c for c in env["candidates"]
             if c["query"] == "out_of_bounds_read"], [])
        self.assertGreaterEqual(
            env["coverage"]["exclusions"].get("unknown_extent", 0), 1)

    def test_read_after_element_write_is_still_a_candidate(self) -> None:
        self.build(READ_AFTER_WRITE)
        env = self.query()
        candidates = [c for c in env["candidates"]
                      if c["query"] == "out_of_bounds_read"]
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["metadata"]["access"], "READ")
        self.assertGreaterEqual(
            env["coverage"]["exclusions"].get("write_direction", 0), 1)

    def test_branch_allocation_uses_the_shorter_reaching_extent(self) -> None:
        self.build(BRANCH_ALLOCATION)
        candidates = self.candidates()
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["metadata"]["extent"], 4)
        self.assertTrue(candidates[0]["paths"])

    def test_cross_translation_unit_static_functions_are_isolated(self) -> None:
        write(self.root, "src/a.c", CROSS_TU_A)
        write(self.root, "src/b.c", CROSS_TU_B)
        full_index(self.root, self.database)
        analyze_scope(self.root, "src", ("defect",), database=self.database)
        candidates = self.candidates()
        self.assertEqual(len(candidates), 1)
        self.assertEqual(
            candidates[0]["metadata"]["anchor_span"]["relative_path"], "src/a.c")
        self.assertEqual(candidates[0]["metadata"]["extent"], 4)

    def test_cpp_new_array_read_is_a_candidate(self) -> None:
        self.build(NEW_ARRAY_READ, name="src/t.cpp")
        env = self.query()
        candidates = [c for c in env["candidates"]
                      if c["query"] == "out_of_bounds_read"]
        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        self.assertEqual(candidate["metadata"]["index"], 4)
        self.assertEqual(candidate["metadata"]["extent"], 4)
        self.assertEqual(candidate["metadata"]["unit"], "bytes")
        self.assertEqual(candidate["subject"]["name"], "p")
        exclusions = env["coverage"]["exclusions"]
        self.assertGreaterEqual(exclusions.get("unknown_extent", 0), 1)
        self.assertGreaterEqual(exclusions.get("unit_mismatch", 0), 1)

    def test_pointer_offset_constant_chain_is_a_candidate(self) -> None:
        self.build(POINTER_OFFSET_FOLD)
        env = self.query()
        candidates = [c for c in env["candidates"]
                      if c["query"] == "out_of_bounds_read"]
        self.assertEqual(len(candidates), 2)
        self.assertEqual({c["metadata"]["index"] for c in candidates}, {4})
        self.assertEqual({c["subject"]["name"] for c in candidates}, {"p"})
        self.assertGreaterEqual(
            env["coverage"]["exclusions"].get("dynamic_index", 0), 1)

    def test_constant_pointer_offset_read_chains_are_candidates(self) -> None:
        self.build(POINTER_OFFSET_READ_CHAINS)
        env = self.query()
        candidates = [c for c in env["candidates"]
                      if c["query"] == "out_of_bounds_read"]
        self.assertEqual(len(candidates), 7)
        by_method = {c["subject"]["method"]: c for c in candidates}
        self.assertEqual(
            set(by_method),
            {"self_offset", "self_offset_negative", "alias_offset",
             "alias_assignment", "declared_alias", "chain",
             "alias_then_base_shift"},
        )
        for method in ("self_offset", "alias_offset", "alias_assignment",
                       "chain", "alias_then_base_shift"):
            candidate = by_method[method]
            self.assertEqual(candidate["defect_key"], "oob_read", method)
            self.assertEqual(candidate["metadata"]["index"], 4, method)
            self.assertEqual(candidate["metadata"]["extent"], 4, method)
            self.assertEqual(candidate["metadata"]["unit"], "bytes", method)
            self.assertEqual(candidate["metadata"]["facets"], ["M7"])
            self.assertEqual(candidate["metadata"]["access"], "READ")
            self.assertTrue(candidate["metadata"]["allocation_point"])
        negative = by_method["self_offset_negative"]
        self.assertEqual(negative["metadata"]["index"], -1)
        self.assertEqual(negative["metadata"]["extent"], 4)
        declared = by_method["declared_alias"]
        self.assertEqual(declared["metadata"]["index"], 4)
        self.assertEqual(declared["metadata"]["extent"], 4)
        self.assertEqual(declared["metadata"]["unit"], "elements")
        self.assertEqual(declared["metadata"]["facets"], ["M7"])
        self.assertEqual(
            declared["metadata"]["extent_source"], "declared_array")
        self.assertEqual(declared["metadata"]["allocation_point"], "")
        self.assertEqual(declared["subject"]["name"], "q")
        self.assertGreaterEqual(
            env["coverage"]["exclusions"].get("valid", 0), 2)

    def test_unproven_pointer_offsets_fail_closed_reads(self) -> None:
        self.build(POINTER_OFFSET_READ_CHAINS)
        env = self.query()
        methods = {c["subject"]["method"] for c in env["candidates"]
                   if c["query"] == "out_of_bounds_read"}
        for method in ("dynamic_offset", "conditional_offset",
                       "cross_type_offset"):
            self.assertNotIn(method, methods)
        exclusions = env["coverage"]["exclusions"]
        self.assertGreaterEqual(exclusions.get("reassigned", 0), 1)
        self.assertGreaterEqual(exclusions.get("unit_mismatch", 0), 1)
        self.assertGreaterEqual(exclusions.get("valid", 0), 2)

    def test_registration_and_category(self) -> None:
        self.assertIn(defect.OUT_OF_BOUNDS_READ, defect.QUERY_NAMES)
        self.assertIn(defect.OUT_OF_BOUNDS_READ, SUPPORTED_DEFECT_QUERIES)
        self.assertIn(
            (defect.OUT_OF_BOUNDS_READ, {}), CATEGORY_QUERIES["memory"])
        self.build(DECLARED_READ)
        for kwargs in ({"category": "memory"}, {"defect_type": "all"}):
            env = query_defect_candidates(
                self.root, database=self.database, **kwargs)
            self.assertEqual(env["status"], "available")
            queries = {candidate["query"] for candidate in env["candidates"]}
            self.assertIn("out_of_bounds_read", queries, kwargs)

    def test_renaming_and_repeat_are_deterministic(self) -> None:
        self.build(DECLARED_READ)
        first = self.candidates()
        second = self.candidates()
        self.assertEqual(len(first), 1)
        self.assertEqual(first, second)

    def test_one_candidate_per_access(self) -> None:
        self.build(HEAP)
        candidates = self.candidates()
        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        self.assertEqual(candidate["metadata"]["access"], "READ")
        self.assertEqual(candidate["metadata"]["index"], 4)
        self.assertEqual(len(candidate["paths"]), 1)


    def test_memory_api_source_reads_are_candidates(self) -> None:
        self.build(MEMORY_SOURCE_MATRIX)
        candidates = self.candidates()
        self.assertEqual(len(candidates), 4)
        pairs = {
            (candidate["subject"]["name"],
             candidate["metadata"]["source_argument_index"],
             candidate["metadata"]["extent"])
            for candidate in candidates
        }
        self.assertEqual(pairs, {("src", 1, 4), ("p", 0, 4)})
        for candidate in candidates:
            self.assertEqual(candidate["resolution_status"], "resolved")
            self.assertEqual(candidate["metadata"]["index"], 8)
            self.assertEqual(candidate["metadata"]["unit"], "bytes")

    def test_memory_api_source_valid_dynamic_and_literal_are_not_candidates(self) -> None:
        self.build(MEMORY_SOURCE_MATRIX)
        env = self.query()
        self.assertEqual(len(candidates := [
            c for c in env["candidates"]
            if c["query"] == "out_of_bounds_read"
        ]), 4)
        exclusions = env["coverage"]["exclusions"]
        self.assertGreaterEqual(exclusions.get("within_extent", 0), 1)
        self.assertGreaterEqual(exclusions.get("unknown_extent", 0), 1)
        self.assertGreaterEqual(exclusions.get("unsupported", 0), 1)

    def test_strlen_source_is_not_modeled(self) -> None:
        self.build(STRLEN_NOT_MODELED)
        self.assertEqual(self.candidates(), [])

    def test_b2_destination_output_is_unchanged_by_source_facts(self) -> None:
        self.build(MEMORY_SOURCE_MATRIX)
        env = self.query("out_of_bounds_write")
        self.assertEqual(
            [c for c in env["candidates"] if c["query"] == "out_of_bounds_write"],
            [])

    def test_memory_api_source_reads_are_deterministic(self) -> None:
        self.build(MEMORY_SOURCE_MATRIX)
        first = self.candidates()
        second = self.candidates()
        self.assertEqual(first, second)

    def test_dynamic_ambiguous_source_is_not_within_extent(self) -> None:
        # The ambiguous source ALLOC's size is dynamic, so it never joins the
        # heap pool; the concrete 8-byte source must not make the 8-byte read
        # look proven in bounds.
        self.build(DYNAMIC_AMBIGUOUS_SOURCE)
        env = self.query()
        self.assertEqual(
            [c for c in env["candidates"]
             if c["query"] == "out_of_bounds_read"], [])
        exclusions = env["coverage"]["exclusions"]
        self.assertGreaterEqual(
            exclusions.get("ambiguous_allocation_scope", 0), 1)
        self.assertEqual(exclusions.get("within_extent", 0), 0)
        self.assertGreaterEqual(
            env["coverage"]["population"]["ambiguous_allocation_scopes"], 1)


if __name__ == "__main__":
    unittest.main()
