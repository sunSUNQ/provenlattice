"""B2 out_of_bounds_write (M5/M6/M8) over the frozen #82/#94/#138 facts.

The query is a pure reader: every fixture below exercises facts the sparse-CFG
producer already published (`buffer_extent_v1`, `memory_access_v1`, and #138's
`subject_decl_scoped` on RELEASE). No test asserts on source text parsing, and
none hardcodes a benchmark identity.
"""

import copy
import tempfile
import unittest
from pathlib import Path

from provenlattice import defect
from provenlattice.analysis_query import query_analysis
from provenlattice.defect_query import query_defect_candidates
from provenlattice.graph import full_index
from provenlattice.orchestrator import analyze_scope


def write(root: Path, relative: str, value: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(value.encode("utf-8"))


DECLARED = r"""
void touch(void) {
    char buf[4];
    buf[4] = 0;
}
"""

BOUNDS_MATRIX = r"""
void touch(void) {
    char buf[4];
    int a[4];
    int i = 0;
    buf[0] = 0;
    buf[3] = 0;
    a[i] = 0;
    a[-1] = 0;
}
"""

RMW = r"""
void touch(void) {
    int a[4];
    a[4] += 1;
}
"""

HEAP = r"""
#include <stdlib.h>
void char_heap(void) {
    char *p = malloc(4);
    p[4] = 0;
}
void int_heap(void) {
    int *q = malloc(16);
    q[5] = 0;
}
"""

MEMORY_API = r"""
#include <string.h>
void over(void) {
    char dst[4];
    memset(dst, 0, 8);
}
void exact(void) {
    char dst[4];
    memset(dst, 0, 4);
}
"""

READ_DIRECTION = r"""
#include <stdlib.h>
void touch(void) {
    char *p = malloc(4);
    char v = p[4];
    (void)v;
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

INTERVENING_RELEASE = r"""
#include <stdlib.h>
void touch(void) {
    char *p = malloc(4);
    free(p);
    p[4] = 0;
}
"""

REALLOCATION = r"""
#include <stdlib.h>
void touch(void) {
    char *p = malloc(4);
    p = malloc(8);
    p[4] = 0;
}
"""

UNKNOWN_ALIAS = r"""
void touch(void *p) {
    p[4] = 0;
}
"""

RENAMED = r"""
void run(void) {
    char buffer[8];
    buffer[8] = 1;
}
"""

SHADOWED_OUTER_OOB = r"""
#include <stdlib.h>
void touch(int c) {
    char *p = malloc(4);
    if (c) { char *p = malloc(8); p[4] = 0; }
    p[4] = 0;
}
"""

SHADOWED_INNER_OOB = r"""
#include <stdlib.h>
void touch(int c) {
    char *p = malloc(8);
    if (c) { char *p = malloc(4); p[4] = 0; }
    p[4] = 0;
}
"""

CROSS_TU_A = r"""
#include <stdlib.h>
static void f(void) {
    char *p = malloc(4);
    p[4] = 0;
}
"""

CROSS_TU_B = r"""
#include <stdlib.h>
static void f(void) {
    char *p = malloc(8);
    p[4] = 0;
}
"""

PLAIN_REASSIGNMENT = r"""
#include <stdlib.h>
void touch(char *q) {
    char *p = malloc(4);
    p = q;
    p[4] = 0;
}
"""

BRANCH_ALLOCATION = r"""
#include <stdlib.h>
void touch(int c) {
    char *p = malloc(4);
    if (c) { p = malloc(8); }
    p[4] = 0;
}
"""

CONDITIONAL_RELEASE = r"""
#include <stdlib.h>
void touch(int c) {
    char *p = malloc(4);
    if (c) { free(p); return; }
    p[4] = 0;
}
"""

HEAP_MEMORY_API = r"""
#include <stdlib.h>
#include <string.h>
void over(void) {
    char *p = malloc(4);
    memset(p, 0, 8);
}
void exact(void) {
    char *p = malloc(8);
    memcpy(p, "ab", 4);
}
"""

BUDGETED_PATH = r"""
#include <stdlib.h>
void sink(void) { }
void touch(void) {
    char *p = malloc(4);
    sink();
    sink();
    p[4] = 0;
}
"""

SELF_WRITE_POINTERS = r"""
#include <stdlib.h>
char *g;

void by_parameter(char *p) {
    p = malloc(4);
    p[4] = 0;
}

void by_global(void) {
    g = malloc(4);
    g[4] = 0;
}
"""

CONDITIONAL_REBINDING = r"""
#include <stdlib.h>
void touch(char *q, int c) {
    char *p = malloc(4);
    if (c) { p = q; }
    p[4] = 0;
}
"""

SHADOW_SCOPE_EXIT = r"""
#include <stdlib.h>
void touch(void) {
    char *p;
    { char *p; p = malloc(4); p[3] = 0; }
    p = malloc(8);
    p[8] = 0;
}
"""

MULTI_ALLOCATION_BUDGET = r"""
#include <stdlib.h>
void sink(void) { }
void touch(int c) {
    char *p;
    if (c) { p = malloc(8); }
    else { p = malloc(4); sink(); sink(); }
    p[4] = 0;
}
"""

SAMELINE_REBINDING = r"""
#include <stdlib.h>
void touch(char *q) {
    char *p = malloc(4); p = q;
    p[4] = 0;
}
"""

NON_BARE_REBINDING = r"""
#include <stdlib.h>
void touch(char *q) {
    char *p = malloc(4);
    p = q + 1;
    p[4] = 0;
}
"""

MERGE_REBINDING = r"""
#include <stdlib.h>
void sink(void) { }
void touch(char *q, int c) {
    char *p = malloc(4);
    if (c) { sink(); }
    p = q;
    p[4] = 0;
}
"""

NESTED_CONDITIONAL_REBINDING = r"""
#include <stdlib.h>
void sink(void) { }
void touch(char *q, int c) {
    char *p = malloc(4);
    if (c) { sink(); p = q; }
    p[4] = 0;
}
"""

JOINT_REBINDING = r"""
#include <stdlib.h>
void touch(char *q, char *r, int c) {
    char *p = malloc(4);
    if (c) { p = q; } else { p = r; }
    p[4] = 0;
}
"""

CHECK_GUARD_REBINDING = r"""
#include <stdlib.h>
void touch(char *q, int *guard) {
    char *p = malloc(4);
    if (guard) { p = q; }
    p[4] = 0;
}
"""

REBINDING_BUDGET = r"""
#include <stdlib.h>
void touch(char *q, int c) {
    char *p = malloc(4);
    if (c) { p = q; }
    p[4] = 0;
}
"""

JOINT_MIXED_REBINDING = r"""
#include <stdlib.h>
void touch(char *q, int c) {
    char *p = malloc(4);
    if (c) { p = q; } else { p = malloc(8); }
    p[4] = 0;
}
"""

PARAMETER_CONDITIONAL_REBINDING = r"""
#include <stdlib.h>
void touch(char *p, char *q, int c) {
    p = malloc(4);
    if (c) { p = q; }
    p[4] = 0;
}
"""

GLOBAL_CONDITIONAL_REBINDING = r"""
#include <stdlib.h>
char *g;
void touch(char *q, int c) {
    g = malloc(4);
    if (c) { g = q; }
    g[4] = 0;
}
"""

CHECK_PARAMETER_REBINDING = r"""
#include <stdlib.h>
void touch(char *p, char *q, int *guard) {
    p = malloc(4);
    if (guard) { p = q; }
    p[4] = 0;
}
"""

SHADOW_RELEASE = r"""
#include <stdlib.h>
void touch(void) {
    char *p = malloc(4);
    { char *p = malloc(8); p[0] = 0; }
    free(p);
    p[4] = 0;
}
"""

INNER_SHADOW_RELEASE = r"""
#include <stdlib.h>
void touch(void) {
    char *p = malloc(4);
    { char *p = malloc(8); free(p); }
    p[4] = 0;
}
"""

SHADOW_RELEASE_MEMSET = r"""
#include <string.h>
#include <stdlib.h>
void touch(void) {
    char *p = malloc(4);
    { char *p = malloc(8); p[0] = 0; }
    free(p);
    memset(p, 0, 8);
}
"""

INNER_SHADOW_RELEASE_MEMSET = r"""
#include <string.h>
#include <stdlib.h>
void touch(void) {
    char *p = malloc(4);
    { char *p = malloc(8); free(p); }
    memset(p, 0, 8);
}
"""

# `posix_memalign` is an out-parameter allocator: its ALLOC fact carries only
# the plain token, so the query infers the scope from the declaration anchors.
# A shadowed release of the outer `p` must not anchor the inner allocation to
# the released outer declaration.
SHADOW_RELEASE_OUT_PARAM = r"""
#include <stdlib.h>
void touch(void) {
    char *p;
    posix_memalign((void **)&p, 8, 4);
    free(p);
    {
        char *p;
        posix_memalign((void **)&p, 8, 8);
        p[4] = 0;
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
        p[8] = 0;
    }
}
"""

# A sibling block's declaration is closed before the out-parameter ALLOC runs;
# it must not anchor that ALLOC to the sibling's scope.
CLOSED_SIBLING_OUT_PARAM = r"""
#include <stdlib.h>
void touch(void) {
    char *p = malloc(4);
    { char *p; }
    posix_memalign((void **)&p, 8, 8);
    p[4] = 0;
}
"""

CLOSED_SIBLING_OUT_PARAM_OOB = r"""
#include <stdlib.h>
void touch(void) {
    char *p;
    { char *p; }
    posix_memalign((void **)&p, 8, 4);
    p[4] = 0;
}
"""

# The outer allocation is followed by an inner shadow block that *uses* its
# own `p`; the next access after the outer ALLOC therefore belongs to the
# inner declaration, and the outer allocation must keep its own scope.
OUTER_ALLOC_INNER_SHADOW = r"""
#include <stdlib.h>
void touch(void) {
    char *p = malloc(4);
    { char *p = malloc(8); p[0] = 1; }
    p[4] = 0;
}
"""

# The inner block allocates its own `p` but never accesses it; the next access
# is outside the block, so the inner ALLOC's declaration cannot be proven.
NO_INNER_ACCESS_OUT_PARAM = r"""
#include <stdlib.h>
void touch(void) {
    char *p = malloc(4);
    { char *p; posix_memalign((void **)&p, 8, 8); }
    p[4] = 0;
}
"""

NO_INNER_ACCESS_OUT_PARAM_OOB8 = r"""
#include <stdlib.h>
void touch(void) {
    char *p = malloc(4);
    { char *p; posix_memalign((void **)&p, 8, 8); }
    p[8] = 0;
}
"""

# The out-parameter allocation's size is dynamic, so it cannot enter the
# constant-extent pool. It may still be the live object, so the proven outer
# allocation must not turn the access into `valid`.
CLOSED_SIBLING_OUT_PARAM_DYNAMIC = r"""
#include <stdlib.h>
void touch(int n) {
    char *p = malloc(8);
    { char *p; }
    posix_memalign((void **)&p, 8, n);
    p[4] = 0;
}
"""

INNER_OUT_PARAM_NO_USE_DYNAMIC = r"""
#include <stdlib.h>
void touch(int n) {
    char *p = malloc(8);
    { char *p; posix_memalign((void **)&p, 8, n); }
    p[4] = 0;
}
"""

# A constant-size ambiguous allocation larger than the access keeps the
# proven in-bounds coverage: every reading contains index 4.
CLOSED_SIBLING_OUT_PARAM_IN_BOUNDS = r"""
#include <stdlib.h>
void touch(void) {
    char *p = malloc(8);
    { char *p; }
    posix_memalign((void **)&p, 8, 8);
    p[4] = 0;
}
"""

HEAP_MEMORY_API_DYNAMIC = r"""
#include <stdlib.h>
#include <string.h>
void touch(int n) {
    char *p = malloc(8);
    { char *p; }
    posix_memalign((void **)&p, 8, n);
    memset(p, 0, 8);
}
"""


NEW_ARRAY_WRITE = r"""
void char_new_write(void) {
    char *p = new char[4];
    p[4] = 0;
}
void char_new_valid(void) {
    char *p = new char[4];
    p[3] = 0;
}
void int_new_write(void) {
    int *p = new int[4];
    p[5] = 0;
}
"""

POINTER_OFFSET_WRITE = r"""
#include <stdlib.h>
void folded(void) {
    char *p = malloc(4);
    *(p + 2 + 2) = 0;
}
void cast_base(void) {
    char *p = malloc(4);
    *((char *)p + 4) = 0;
}
void dynamic_chain(int i) {
    char *p = malloc(4);
    *(p + 2 + i) = 0;
}
"""

POINTER_OFFSET_CHAINS = r"""
#include <stdlib.h>
void self_offset(void) {
    char *p = malloc(4);
    p += 4;
    p[0] = 0;
}
void self_offset_valid(void) {
    char *p = malloc(4);
    p += 2;
    p[1] = 0;
}
void self_offset_negative(void) {
    char *p = malloc(4);
    p -= 1;
    p[0] = 0;
}
void alias_offset(void) {
    char *p = malloc(4);
    char *q = p + 1;
    q[3] = 0;
}
void alias_offset_valid(void) {
    char *p = malloc(4);
    char *q = p + 1;
    q[2] = 0;
}
void alias_assignment(void) {
    char *p = malloc(4);
    char *q;
    q = p + 3;
    q[1] = 0;
}
void declared_alias(void) {
    char a[4];
    char *q = a + 1;
    q[3] = 0;
}
void chain(void) {
    char *p = malloc(4);
    p += 2;
    char *q = p + 1;
    q[1] = 0;
}
void alias_then_base_shift(void) {
    char *p = malloc(4);
    char *q = p + 1;
    p += 1;
    q[3] = 0;
}
void dynamic_offset(int i) {
    char *p = malloc(4);
    p += i;
    p[0] = 0;
}
void conditional_offset(int c) {
    char *p = malloc(4);
    if (c) { p += 4; }
    p[0] = 0;
}
void cross_type_offset(void) {
    char *p = malloc(4);
    int *q = p;
    q[0] = 0;
}
"""

class OutOfBoundsWriteTests(unittest.TestCase):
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

    def query(self, defect_type: str = "out_of_bounds_write", **kwargs) -> dict:
        return query_defect_candidates(
            self.root, defect_type=defect_type, database=self.database, **kwargs)

    def candidates(self, defect_type: str = "out_of_bounds_write") -> list[dict]:
        env = self.query(defect_type)
        self.assertEqual(env["status"], "available", env.get("reason"))
        return [
            candidate for candidate in env["candidates"]
            if candidate["query"] == "out_of_bounds_write"
        ]

    def test_declared_array_write_is_a_candidate(self) -> None:
        self.build(DECLARED)
        candidates = self.candidates()
        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        self.assertEqual(candidate["defect_key"], "oob_write")
        self.assertEqual(candidate["resolution_status"], "resolved")
        self.assertEqual(candidate["metadata"]["facets"], ["M8", "M5"])
        self.assertEqual(candidate["metadata"]["index"], 4)
        self.assertEqual(candidate["metadata"]["extent"], 4)
        self.assertEqual(candidate["subject"]["name"], "buf")
        self.assertTrue(candidate["evidence_id"].startswith("E-DEFECT-"))
        self.assertTrue(candidate["source_evidence"])
        self.assertIn("extent", " ".join(
            fact.get("kind", "") for fact in candidate["facts"]))

    def test_valid_dynamic_and_negative_indices(self) -> None:
        self.build(BOUNDS_MATRIX)
        env = self.query()
        candidates = [c for c in env["candidates"]
                      if c["query"] == "out_of_bounds_write"]
        # #104 publishes negative constant indices, so `a[-1]` is a candidate.
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["metadata"]["index"], -1)
        self.assertEqual(candidates[0]["metadata"]["extent"], 4)
        exclusions = env["coverage"]["exclusions"]
        self.assertGreaterEqual(exclusions.get("valid", 0), 2)
        self.assertGreaterEqual(exclusions.get("dynamic_index", 0), 1)

    def test_read_modify_write_counts_as_a_write_direction(self) -> None:
        self.build(RMW)
        candidates = self.candidates()
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["metadata"]["access"], "READ_MODIFY_WRITE")
        self.assertEqual(candidates[0]["metadata"]["facets"], ["M8", "M5"])

    def test_heap_char_is_a_candidate_and_non_char_is_unit_mismatch(self) -> None:
        self.build(HEAP)
        env = self.query()
        candidates = [c for c in env["candidates"]
                      if c["query"] == "out_of_bounds_write"]
        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        self.assertEqual(candidate["subject"]["name"], "p")
        self.assertEqual(candidate["metadata"]["facets"], ["M8", "M6"])
        self.assertTrue(candidate["metadata"]["allocation_point"])
        self.assertEqual(candidate["metadata"]["reach"], "reachable")
        self.assertGreaterEqual(env["coverage"]["exclusions"].get("unit_mismatch", 0), 1)

    def test_memory_api_length_over_extent_is_a_candidate(self) -> None:
        self.build(MEMORY_API)
        candidates = self.candidates()
        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        self.assertEqual(candidate["metadata"]["facets"], ["M8", "M5"])
        self.assertEqual(candidate["metadata"]["index"], 8)
        self.assertEqual(candidate["metadata"]["extent"], 4)
        self.assertEqual(candidate["metadata"]["unit"], "bytes")

    def test_read_direction_is_not_reported(self) -> None:
        self.build(READ_DIRECTION)
        env = self.query()
        self.assertEqual(
            [c for c in env["candidates"] if c["query"] == "out_of_bounds_write"],
            [])
        self.assertGreaterEqual(
            env["coverage"]["exclusions"].get("read_direction", 0), 1)

    def test_unevaluated_and_address_of_are_not_accesses(self) -> None:
        self.build(UNEVALUATED)
        self.assertEqual(self.candidates(), [])

    def test_intervening_release_is_not_judged_as_bounds(self) -> None:
        self.build(INTERVENING_RELEASE)
        env = self.query(confidence_gate=None)
        self.assertEqual(
            [c for c in env["candidates"] if c["query"] == "out_of_bounds_write"],
            [])
        self.assertGreaterEqual(
            env["coverage"]["exclusions"].get("intervening_release", 0), 1)

    def test_reallocation_uses_the_latest_extent(self) -> None:
        self.build(REALLOCATION)
        env = self.query()
        self.assertEqual(
            [c for c in env["candidates"] if c["query"] == "out_of_bounds_write"],
            [])
        self.assertGreaterEqual(env["coverage"]["exclusions"].get("valid", 0), 1)

    def test_unknown_alias_is_not_judged(self) -> None:
        self.build(UNKNOWN_ALIAS)
        env = self.query(confidence_gate=None)
        self.assertEqual(
            [c for c in env["candidates"] if c["query"] == "out_of_bounds_write"],
            [])

    def test_cpp_new_array_write_is_a_candidate(self) -> None:
        self.build(NEW_ARRAY_WRITE, name="src/t.cpp")
        env = self.query()
        candidates = [c for c in env["candidates"]
                      if c["query"] == "out_of_bounds_write"]
        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        self.assertEqual(candidate["metadata"]["index"], 4)
        self.assertEqual(candidate["metadata"]["extent"], 4)
        self.assertEqual(candidate["metadata"]["unit"], "bytes")
        self.assertEqual(candidate["subject"]["name"], "p")
        exclusions = env["coverage"]["exclusions"]
        self.assertGreaterEqual(exclusions.get("valid", 0), 1)
        self.assertGreaterEqual(exclusions.get("unit_mismatch", 0), 1)

    def test_pointer_offset_constant_chain_is_a_candidate(self) -> None:
        self.build(POINTER_OFFSET_WRITE)
        env = self.query()
        candidates = [c for c in env["candidates"]
                      if c["query"] == "out_of_bounds_write"]
        self.assertEqual(len(candidates), 2)
        self.assertEqual({c["metadata"]["index"] for c in candidates}, {4})
        self.assertEqual({c["subject"]["name"] for c in candidates}, {"p"})
        self.assertGreaterEqual(
            env["coverage"]["exclusions"].get("dynamic_index", 0), 1)

    def test_constant_pointer_offset_chains_are_candidates(self) -> None:
        self.build(POINTER_OFFSET_CHAINS)
        env = self.query()
        candidates = [c for c in env["candidates"]
                      if c["query"] == "out_of_bounds_write"]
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
            self.assertEqual(candidate["metadata"]["index"], 4, method)
            self.assertEqual(candidate["metadata"]["extent"], 4, method)
            self.assertEqual(candidate["metadata"]["unit"], "bytes", method)
            self.assertEqual(candidate["metadata"]["facets"], ["M8", "M6"])
            self.assertTrue(candidate["metadata"]["allocation_point"])
        negative = by_method["self_offset_negative"]
        self.assertEqual(negative["metadata"]["index"], -1)
        self.assertEqual(negative["metadata"]["extent"], 4)
        declared = by_method["declared_alias"]
        self.assertEqual(declared["metadata"]["index"], 4)
        self.assertEqual(declared["metadata"]["extent"], 4)
        self.assertEqual(declared["metadata"]["unit"], "elements")
        self.assertEqual(declared["metadata"]["facets"], ["M8", "M5"])
        self.assertEqual(
            declared["metadata"]["extent_source"], "declared_array")
        self.assertEqual(declared["metadata"]["allocation_point"], "")
        self.assertEqual(declared["subject"]["name"], "q")
        self.assertGreaterEqual(
            env["coverage"]["exclusions"].get("valid", 0), 2)

    def test_unproven_pointer_offsets_fail_closed(self) -> None:
        self.build(POINTER_OFFSET_CHAINS)
        env = self.query()
        methods = {c["subject"]["method"] for c in env["candidates"]
                   if c["query"] == "out_of_bounds_write"}
        for method in ("dynamic_offset", "conditional_offset",
                       "cross_type_offset"):
            self.assertNotIn(method, methods)
        exclusions = env["coverage"]["exclusions"]
        self.assertGreaterEqual(exclusions.get("reassigned", 0), 1)
        self.assertGreaterEqual(exclusions.get("unit_mismatch", 0), 1)
        self.assertGreaterEqual(exclusions.get("valid", 0), 2)

    def test_memory_category_and_all_include_the_query(self) -> None:
        self.build(DECLARED)
        for kwargs in ({"category": "memory"}, {"defect_type": "all"}):
            env = query_defect_candidates(
                self.root, database=self.database, **kwargs)
            self.assertEqual(env["status"], "available")
            queries = {candidate["query"] for candidate in env["candidates"]}
            self.assertIn("out_of_bounds_write", queries, kwargs)

    def test_renaming_and_repeat_are_deterministic(self) -> None:
        self.build(RENAMED)
        first = self.candidates()
        second = self.candidates()
        self.assertEqual(len(first), 1)
        self.assertEqual(first, second)
        self.assertEqual(first[0]["subject"]["name"], "buffer")

    def test_candidate_introduces_no_other_query_regression(self) -> None:
        self.build(DECLARED)
        env = self.query("out_of_bounds_write")
        bundles = {bundle["candidate_id"] for bundle in env["evidence_bundles"]}
        for candidate in env["candidates"]:
            self.assertIn(candidate["evidence_id"], bundles)

    def test_shadowed_pointers_do_not_share_extents(self) -> None:
        for body, expected_extent in (
            (SHADOWED_OUTER_OOB, 4),
            (SHADOWED_INNER_OOB, 4),
        ):
            with self.subTest(body=body[:40]):
                self.setUp()
                self.build(body)
                candidates = self.candidates()
                self.assertEqual(len(candidates), 1)
                self.assertEqual(candidates[0]["metadata"]["extent"], expected_extent)
                self.tearDown()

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

    def test_plain_reassignment_kills_the_old_allocation(self) -> None:
        self.build(PLAIN_REASSIGNMENT)
        env = self.query(confidence_gate=None)
        self.assertEqual(
            [c for c in env["candidates"] if c["query"] == "out_of_bounds_write"],
            [])
        self.assertGreaterEqual(
            env["coverage"]["exclusions"].get("reassigned", 0), 1)

    def test_branch_allocation_still_proves_the_shorter_path(self) -> None:
        self.build(BRANCH_ALLOCATION)
        candidates = self.candidates()
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["metadata"]["extent"], 4)
        self.assertTrue(candidates[0]["paths"])

    def test_conditional_release_does_not_hide_the_free_path(self) -> None:
        self.build(CONDITIONAL_RELEASE)
        candidates = self.candidates()
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["metadata"]["extent"], 4)

    def test_heap_memory_api_uses_the_allocation_extent(self) -> None:
        self.build(HEAP_MEMORY_API)
        candidates = self.candidates()
        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        self.assertEqual(candidate["metadata"]["facets"], ["M8", "M6"])
        self.assertEqual(candidate["metadata"]["index"], 8)
        self.assertEqual(candidate["metadata"]["extent"], 4)

    def test_path_budget_downgrades_reachability(self) -> None:
        self.build(BUDGETED_PATH)
        constrained = self.query(max_hops=1, max_paths=1)
        limited = [c for c in constrained["candidates"]
                   if c["query"] == "out_of_bounds_write"]
        self.assertEqual(len(limited), 1)
        self.assertEqual(limited[0]["resolution_status"], "ambiguous")
        self.assertEqual(limited[0]["paths"], [])
        self.assertTrue(any("budget" in item
                            for item in limited[0]["missing_evidence"]))
        unrestricted = [c for c in self.query()["candidates"]
                        if c["query"] == "out_of_bounds_write"]
        self.assertEqual(len(unrestricted), 1)
        self.assertEqual(unrestricted[0]["resolution_status"], "resolved")
        self.assertTrue(unrestricted[0]["paths"])

    def test_parameter_and_global_self_writes_are_not_rebindings(self) -> None:
        self.build(SELF_WRITE_POINTERS)
        candidates = self.candidates()
        self.assertEqual(len(candidates), 2)
        self.assertEqual(
            sorted(candidate["metadata"]["extent"] for candidate in candidates),
            [4, 4])
        for candidate in candidates:
            self.assertEqual(candidate["resolution_status"], "resolved")
            self.assertNotIn(
                "nearest same-identity",
                " ".join(candidate["missing_evidence"]))

    def test_conditional_rebinding_keeps_the_unbound_path(self) -> None:
        self.build(CONDITIONAL_REBINDING)
        candidates = self.candidates()
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["metadata"]["extent"], 4)

    def test_shadow_scope_exit_joins_the_outer_allocation(self) -> None:
        self.build(SHADOW_SCOPE_EXIT)
        candidates = self.candidates()
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["metadata"]["extent"], 8)
        self.assertEqual(candidates[0]["metadata"]["index"], 8)

    def test_multi_allocation_budget_keeps_the_truncated_smaller_extent(self) -> None:
        self.build(MULTI_ALLOCATION_BUDGET)
        constrained = self.query(max_hops=2, max_paths=1)
        limited = [c for c in constrained["candidates"]
                   if c["query"] == "out_of_bounds_write"]
        self.assertEqual(len(limited), 1)
        self.assertEqual(limited[0]["resolution_status"], "ambiguous")
        self.assertEqual(limited[0]["metadata"]["extent"], 4)
        self.assertEqual(limited[0]["paths"], [])
        self.assertTrue(any("budget" in item
                            for item in limited[0]["missing_evidence"]))
        unrestricted = [c for c in self.query()["candidates"]
                        if c["query"] == "out_of_bounds_write"]
        self.assertEqual(len(unrestricted), 1)
        self.assertEqual(unrestricted[0]["resolution_status"], "resolved")
        self.assertEqual(unrestricted[0]["metadata"]["extent"], 4)

    def test_same_line_rebinding_still_kills_the_allocation(self) -> None:
        self.build(SAMELINE_REBINDING)
        env = self.query(confidence_gate=None)
        self.assertEqual(
            [c for c in env["candidates"] if c["query"] == "out_of_bounds_write"],
            [])
        self.assertGreaterEqual(
            env["coverage"]["exclusions"].get("reassigned", 0), 1)

    def test_non_bare_rebinding_still_kills_the_allocation(self) -> None:
        self.build(NON_BARE_REBINDING)
        env = self.query(confidence_gate=None)
        self.assertEqual(
            [c for c in env["candidates"] if c["query"] == "out_of_bounds_write"],
            [])
        self.assertGreaterEqual(
            env["coverage"]["exclusions"].get("reassigned", 0), 1)

    def test_unconditional_rebinding_after_a_merge_kills_the_allocation(self) -> None:
        self.build(MERGE_REBINDING)
        env = self.query(confidence_gate=None)
        self.assertEqual(
            [c for c in env["candidates"] if c["query"] == "out_of_bounds_write"],
            [])
        self.assertGreaterEqual(
            env["coverage"]["exclusions"].get("reassigned", 0), 1)

    def test_conditional_rebinding_after_a_call_keeps_the_other_path(self) -> None:
        self.build(NESTED_CONDITIONAL_REBINDING)
        candidates = self.candidates()
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["metadata"]["extent"], 4)
        self.assertEqual(candidates[0]["metadata"]["index"], 4)

    def test_shadow_release_of_this_scope_is_a_uaf_handoff(self) -> None:
        # #138 publishes the release's scoped declaration. This `free(p)`
        # releases the outer allocation, so the later `p[4]` is a
        # use-after-free (M2), not an out-of-bounds write: B2 excludes it and
        # names the handoff instead of keeping an ambiguous candidate.
        self.build(SHADOW_RELEASE)
        env = self.query(confidence_gate=None)
        self.assertEqual(
            [c for c in env["candidates"] if c["query"] == "out_of_bounds_write"],
            [])
        self.assertGreaterEqual(
            env["coverage"]["exclusions"].get("intervening_release", 0), 1)

    def test_inner_shadow_release_keeps_the_outer_allocation_resolved(self) -> None:
        # The inner `free(p)` releases the inner declaration, so the outer
        # malloc(4) is still alive at `p[4] = 0`: a definite OOB candidate.
        self.build(INNER_SHADOW_RELEASE)
        candidates = self.candidates()
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["resolution_status"], "resolved")
        self.assertEqual(candidates[0]["metadata"]["index"], 4)
        self.assertEqual(candidates[0]["metadata"]["extent"], 4)
        self.assertEqual(candidates[0]["uncertain_facts"], [])
        self.assertFalse(any(
            "released declaration" in item
            for item in candidates[0]["missing_evidence"]))

    def test_memory_api_shadow_release_outer_is_a_uaf_handoff(self) -> None:
        self.build(SHADOW_RELEASE_MEMSET)
        env = self.query(confidence_gate=None)
        self.assertEqual(
            [c for c in env["candidates"] if c["query"] == "out_of_bounds_write"],
            [])
        self.assertGreaterEqual(
            env["coverage"]["exclusions"].get("intervening_release", 0), 1)

    def test_memory_api_inner_shadow_release_is_resolved(self) -> None:
        self.build(INNER_SHADOW_RELEASE_MEMSET)
        candidates = self.candidates()
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["resolution_status"], "resolved")
        self.assertEqual(candidates[0]["metadata"]["access_kind"], "memory_length")
        self.assertEqual(candidates[0]["metadata"]["index"], 8)
        self.assertEqual(candidates[0]["metadata"]["extent"], 4)

    def test_out_param_allocation_does_not_inherit_the_released_scope(self) -> None:
        # The inner 8-byte allocation is live and `p[4]` is in bounds. Before
        # the declaration anchors were consumed, the inner ALLOC inherited the
        # released outer declaration's scope and joined the outer malloc(4),
        # producing a resolved false positive.
        self.build(SHADOW_RELEASE_OUT_PARAM)
        env = self.query(confidence_gate=None)
        self.assertEqual(
            [c for c in env["candidates"] if c["query"] == "out_of_bounds_write"],
            [])
        self.assertGreaterEqual(env["coverage"]["exclusions"].get("valid", 0), 1)

    def test_out_param_allocation_keeps_the_inner_extent(self) -> None:
        # The same scope bug hid a true OOB: `p[8]` on the inner 8-byte
        # allocation must resolve against extent 8, not become no_join.
        self.build(SHADOW_RELEASE_OUT_PARAM_OOB)
        candidates = self.candidates()
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["resolution_status"], "resolved")
        self.assertEqual(candidates[0]["metadata"]["index"], 8)
        self.assertEqual(candidates[0]["metadata"]["extent"], 8)

    def test_closed_sibling_declaration_does_not_anchor_out_param(self) -> None:
        # The `{ char *p; }` block is closed before posix_memalign; the inner
        # declaration's scope must not be inherited by the new 8-byte ALLOC.
        # The correct extent (8) is no longer provable, so the candidate is an
        # explicit ambiguous one rather than silent valid/in-bounds.
        self.build(CLOSED_SIBLING_OUT_PARAM)
        env = self.query(confidence_gate=None)
        candidates = [
            c for c in env["candidates"]
            if c["query"] == "out_of_bounds_write"
        ]
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["resolution_status"], "ambiguous")
        self.assertEqual(candidates[0]["metadata"]["index"], 4)
        self.assertEqual(candidates[0]["metadata"]["extent"], 4)
        self.assertIn(
            "ALLOCATION_SCOPE",
            [fact.get("fact") for fact in candidates[0]["uncertain_facts"]])
        self.assertGreaterEqual(
            env["coverage"]["population"]["ambiguous_allocation_scopes"], 1)

    def test_closed_sibling_declaration_keeps_true_oob(self) -> None:
        # Symmetric shape: the out-parameter allocation is 4 bytes; `p[4]` is
        # a true OOB on the outer declaration. The closed sibling prevents a
        # resolved claim, so the OOB is reported ambiguously, not dropped.
        self.build(CLOSED_SIBLING_OUT_PARAM_OOB)
        candidates = self.candidates()
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["resolution_status"], "ambiguous")
        self.assertEqual(candidates[0]["metadata"]["index"], 4)
        self.assertEqual(candidates[0]["metadata"]["extent"], 4)
        self.assertIn(
            "ALLOCATION_SCOPE",
            [fact.get("fact") for fact in candidates[0]["uncertain_facts"]])

    def test_no_inner_access_out_param_is_not_silently_valid(self) -> None:
        # The inner ALLOC has no access before its block closes; the block-out
        # access must not prove an in-bounds read on the inner allocation.
        self.build(NO_INNER_ACCESS_OUT_PARAM)
        candidates = self.candidates()
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["resolution_status"], "ambiguous")
        self.assertEqual(candidates[0]["metadata"]["index"], 4)
        self.assertEqual(candidates[0]["metadata"]["extent"], 4)
        self.assertIn(
            "ALLOCATION_SCOPE",
            [fact.get("fact") for fact in candidates[0]["uncertain_facts"]])

    def test_no_inner_access_out_param_uses_outer_extent(self) -> None:
        # The inner 8-byte ALLOC must not lend its extent to the outer access:
        # the candidate keeps the outer 4-byte extent and is explicitly
        # ambiguous.
        self.build(NO_INNER_ACCESS_OUT_PARAM_OOB8)
        candidates = self.candidates()
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["resolution_status"], "ambiguous")
        self.assertEqual(candidates[0]["metadata"]["index"], 8)
        self.assertEqual(candidates[0]["metadata"]["extent"], 4)
        self.assertIn(
            "ALLOCATION_SCOPE",
            [fact.get("fact") for fact in candidates[0]["uncertain_facts"]])

    def _assert_not_silently_valid(self, env: dict) -> None:
        self.assertEqual(
            [c for c in env["candidates"]
             if c["query"] == "out_of_bounds_write"], [])
        exclusions = env["coverage"]["exclusions"]
        self.assertGreaterEqual(
            exclusions.get("ambiguous_allocation_scope", 0), 1)
        self.assertEqual(exclusions.get("valid", 0), 0)
        self.assertGreaterEqual(
            env["coverage"]["population"]["ambiguous_allocation_scopes"], 1)

    def test_closed_sibling_dynamic_allocation_is_not_silently_valid(self) -> None:
        # The ambiguous ALLOC's size is dynamic, so it never joins the heap
        # pool; the outer 8-byte allocation must not turn `p[4]` into `valid`.
        self.build(CLOSED_SIBLING_OUT_PARAM_DYNAMIC)
        self._assert_not_silently_valid(self.query(confidence_gate=None))

    def test_inner_dynamic_allocation_without_use_is_not_silently_valid(
        self,
    ) -> None:
        # The facts cannot distinguish this from the closed-sibling shape, so
        # the in-bounds claim must fail closed the same way.
        self.build(INNER_OUT_PARAM_NO_USE_DYNAMIC)
        self._assert_not_silently_valid(self.query(confidence_gate=None))

    def test_constant_ambiguous_allocation_keeps_in_bounds_coverage(self) -> None:
        # All readings (8-byte outer allocation, 8-byte ambiguous ALLOC)
        # contain index 4, so the proven in-bounds coverage is kept.
        self.build(CLOSED_SIBLING_OUT_PARAM_IN_BOUNDS)
        env = self.query(confidence_gate=None)
        self.assertEqual(
            [c for c in env["candidates"]
             if c["query"] == "out_of_bounds_write"], [])
        exclusions = env["coverage"]["exclusions"]
        self.assertGreaterEqual(exclusions.get("valid", 0), 1)
        self.assertEqual(exclusions.get("ambiguous_allocation_scope", 0), 0)

    def test_memory_api_dynamic_allocation_is_not_within_extent(self) -> None:
        self.build(HEAP_MEMORY_API_DYNAMIC)
        env = self.query(confidence_gate=None)
        self.assertEqual(
            [c for c in env["candidates"]
             if c["query"] == "out_of_bounds_write"], [])
        exclusions = env["coverage"]["exclusions"]
        self.assertGreaterEqual(
            exclusions.get("ambiguous_allocation_scope", 0), 1)
        self.assertEqual(exclusions.get("within_extent", 0), 0)

    def test_outer_allocation_keeps_its_scope_across_inner_shadow(self) -> None:
        # The next access after the outer ALLOC belongs to the inner `p`; the
        # outer 4-byte allocation must still resolve `p[4]` after the block.
        self.build(OUTER_ALLOC_INNER_SHADOW)
        candidates = self.candidates()
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["resolution_status"], "resolved")
        self.assertEqual(candidates[0]["metadata"]["index"], 4)
        self.assertEqual(candidates[0]["metadata"]["extent"], 4)

    def test_tokenless_release_keeps_the_legacy_ambiguous_shape(self) -> None:
        # Simulate a pre-#138 cached row: the RELEASE keeps its plain
        # `subject_decl` but loses `subject_decl_scoped`. The query must fall
        # back to the inference + potential-release answer and stay ambiguous,
        # never resolve by assumption.
        self.build(SHADOW_RELEASE)
        env = query_analysis(
            self.root, "sparse_cfg", file_path="src/t.c",
            database=self.database)
        self.assertEqual(env["status"], "available")
        events = copy.deepcopy(env["events"])
        stripped = 0
        for event in events:
            annotations = event.get("annotations") or {}
            if (event.get("event_type") == "RELEASE"
                    and annotations.pop("subject_decl_scoped", None) is not None):
                stripped += 1
            event["annotations"] = annotations
            event["metadata"] = dict(annotations)
        self.assertGreaterEqual(stripped, 1)
        edges = [
            {
                "edge_id": edge["analysis_edge_id"],
                "src_event_id": edge["src_id"],
                "dst_event_id": edge["dst_id"],
                "relation": edge["kind"],
                "flags": tuple((edge.get("payload") or {}).get("flags", ())),
                "metadata": edge.get("payload") or {},
            }
            for edge in env["edges"]
        ]
        result = defect.run(defect.OUT_OF_BOUNDS_WRITE, events, edges)
        self.assertEqual(len(result.candidates), 1)
        self.assertEqual(result.candidates[0].resolution_status, defect.AMBIGUOUS)
        self.assertIn(
            "RELEASE_SCOPE",
            [fact.get("fact") for fact in result.candidates[0].uncertain_facts])


    def test_joint_rebindings_on_all_arms_kill_the_allocation(self) -> None:
        self.build(JOINT_REBINDING)
        env = self.query(confidence_gate=None)
        self.assertEqual(
            [c for c in env["candidates"] if c["query"] == "out_of_bounds_write"],
            [])
        self.assertGreaterEqual(
            env["coverage"]["exclusions"].get("reassigned", 0), 1)

    def test_check_guard_rebinding_keeps_the_other_arm(self) -> None:
        self.build(CHECK_GUARD_REBINDING)
        candidates = self.candidates()
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["metadata"]["extent"], 4)

    def test_rebinding_budget_downgrades_instead_of_excluding(self) -> None:
        self.build(REBINDING_BUDGET)
        constrained = self.query(max_hops=1, max_paths=1)
        limited = [c for c in constrained["candidates"]
                   if c["query"] == "out_of_bounds_write"]
        self.assertEqual(len(limited), 1)
        self.assertEqual(limited[0]["resolution_status"], "ambiguous")
        self.assertTrue(any("budget" in item
                            for item in limited[0]["missing_evidence"]))

    def test_mixed_arm_rebinding_does_not_keep_the_old_allocation(self) -> None:
        self.build(JOINT_MIXED_REBINDING)
        env = self.query(confidence_gate=None)
        self.assertEqual(
            [c for c in env["candidates"] if c["query"] == "out_of_bounds_write"],
            [])

    def test_parameter_conditional_rebinding_keeps_the_other_arm(self) -> None:
        self.build(PARAMETER_CONDITIONAL_REBINDING)
        candidates = self.candidates()
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["metadata"]["extent"], 4)

    def test_global_conditional_rebinding_keeps_the_other_arm(self) -> None:
        self.build(GLOBAL_CONDITIONAL_REBINDING)
        candidates = self.candidates()
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["metadata"]["extent"], 4)

    def test_check_parameter_rebinding_keeps_the_other_arm(self) -> None:
        self.build(CHECK_PARAMETER_REBINDING)
        candidates = self.candidates()
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["metadata"]["extent"], 4)


if __name__ == "__main__":
    unittest.main()
