"""Phase 2B B-lite: gated MAY_PARALLEL candidate resolution.

The v1 gate (``race_may_parallel_v1``) is additive and default-off. These
tests pin the formal per-pair resolution on the frozen F01-F18/F09b fixtures,
the legacy byte-compatible path, the MGS boundary, and the aggregation rules
that prevent one certain pair from resolving a still-uncertain candidate.
"""

import json
import tempfile
import unittest
from pathlib import Path

from provenlattice.analysis_query import AnalysisRequestError
from provenlattice.defect import (
    RACE_ACCESS_UNKNOWN,
    _access_pair_state,
    _race_resolution_v1,
)
from provenlattice.defect_query import query_defect_candidates
from provenlattice.evidence_projection.candidate_suggest import evaluate_candidate
from provenlattice.graph import full_index
from provenlattice.orchestrator import analyze_scope
from tests.test_race_may_parallel_shadow import (
    F01,
    F02,
    F06,
    F07,
    F08,
    F09,
    F09b,
    F10,
    F11,
    F12,
    F13,
    F14,
    F15,
    F16,
    F17,
    F18,
)

F03 = r"""
#include <pthread.h>
pthread_mutex_t a = PTHREAD_MUTEX_INITIALIZER;
pthread_mutex_t b = PTHREAD_MUTEX_INITIALIZER;
void *w1(void *arg) {
    (void)arg;
    pthread_mutex_lock(&a);
    pthread_mutex_lock(&b);
    pthread_mutex_unlock(&b);
    pthread_mutex_unlock(&a);
    return 0;
}
void *w2(void *arg) {
    (void)arg;
    pthread_mutex_lock(&b);
    pthread_mutex_lock(&a);
    pthread_mutex_unlock(&a);
    pthread_mutex_unlock(&b);
    return 0;
}
int main(void) {
    pthread_t t1, t2;
    pthread_create(&t1, 0, w1, 0);
    pthread_create(&t2, 0, w2, 0);
    pthread_join(t1, 0);
    pthread_join(t2, 0);
    return 0;
}
"""

F04 = r"""
#include <pthread.h>
pthread_mutex_t a = PTHREAD_MUTEX_INITIALIZER;
pthread_mutex_t b = PTHREAD_MUTEX_INITIALIZER;
void *w1(void *arg) {
    (void)arg;
    pthread_mutex_lock(&a);
    pthread_mutex_lock(&b);
    pthread_mutex_unlock(&b);
    pthread_mutex_unlock(&a);
    return 0;
}
void *w2(void *arg) {
    (void)arg;
    pthread_mutex_lock(&a);
    pthread_mutex_lock(&b);
    pthread_mutex_unlock(&b);
    pthread_mutex_unlock(&a);
    return 0;
}
int main(void) {
    pthread_t t1, t2;
    pthread_create(&t1, 0, w1, 0);
    pthread_create(&t2, 0, w2, 0);
    pthread_join(t1, 0);
    pthread_join(t2, 0);
    return 0;
}
"""

F05 = r"""
int f(void) {
    int shared;
    shared = 1;
    return shared;
}
int g(void) {
    int shared;
    shared = 2;
    return shared;
}
int main(void) {
    return f() + g();
}
"""

def _many_writes() -> str:
    return "\n".join(
        f"    shared_counter = {index};" for index in range(12)
    )


MANY_OVERLAPPING_WORKERS = (
    "#include <pthread.h>\n"
    "int shared_counter;\n"
    "void *worker_a(void *arg) {\n"
    "    (void)arg;\n"
    + _many_writes()
    + "\n    return 0;\n}\n"
    "void *worker_b(void *arg) {\n"
    "    (void)arg;\n"
    + _many_writes()
    + "\n    return 0;\n}\n"
    "int main(void) {\n"
    "    pthread_t a, b;\n"
    "    pthread_create(&a, 0, worker_a, 0);\n"
    "    pthread_create(&b, 0, worker_b, 0);\n"
    "    pthread_join(a, 0);\n"
    "    pthread_join(b, 0);\n"
    "    return 0;\n"
    "}\n"
)

MANY_ORDERED_WORKERS = (
    "#include <pthread.h>\n"
    "int shared_counter;\n"
    "void *worker(void *arg) {\n"
    "    (void)arg;\n"
    + _many_writes()
    + "\n    return 0;\n}\n"
    "int main(void) {\n"
    "    pthread_t a;\n"
    "    pthread_create(&a, 0, worker, 0);\n"
    "    pthread_join(a, 0);\n"
    "    pthread_create(&a, 0, worker, 0);\n"
    "    pthread_join(a, 0);\n"
    + _many_writes()
    + "\n    return 0;\n"
    "}\n"
)


FIXTURES = {
    "F01": F01,
    "F02": F02,
    "F03": F03,
    "F04": F04,
    "F05": F05,
    "F06": F06,
    "F07": F07,
    "F08": F08,
    "F09": F09,
    "F09b": F09b,
    "F10": F10,
    "F11": F11,
    "F12": F12,
    "F13": F13,
    "F14": F14,
    "F15": F15,
    "F16": F16,
    "F17": F17,
    "F18": F18,
}

# (candidate_count, resolution_status or None)
V1_EXPECTED = {
    "F01": (1, "resolved"),
    "F02": (0, None),
    "F03": (0, None),
    "F04": (0, None),
    "F05": (0, None),
    "F06": (0, None),
    "F07": (0, None),
    "F08": (0, None),
    "F09": (1, "ambiguous"),
    "F09b": (1, "ambiguous"),
    "F10": (1, "ambiguous"),
    "F11": (1, "resolved"),
    "F12": (0, None),
    "F13": (1, "ambiguous"),
    "F14": (1, "resolved"),
    "F15": (1, "resolved"),
    "F16": (1, "ambiguous"),
    "F17": (1, "ambiguous"),
    "F18": (0, None),
}

LEGACY_EXPECTED = {
    "F01": 1,
    "F02": 0,
    "F03": 0,
    "F04": 0,
    "F05": 0,
    "F06": 0,
    "F07": 0,
    "F08": 0,
    "F09": 1,
    "F09b": 1,
    "F10": 1,
    "F11": 1,
    "F12": 1,
    "F13": 1,
    "F14": 0,
    "F15": 0,
    "F16": 1,
    "F17": 1,
    "F18": 1,
}


def _build(body: str) -> tuple[Path, Path, tempfile.TemporaryDirectory]:
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name) / "repo"
    database = Path(tmp.name) / "graph.db"
    path = root / "src" / "program.c"
    path.parent.mkdir(parents=True)
    path.write_text(body, encoding="utf-8")
    full_index(root, database)
    analyze_scope(root, "src", ("defect",), database=database)
    return root, database, tmp


def _race(root: Path, database: Path, version: str) -> dict:
    return query_defect_candidates(
        root, defect_type="race_condition", database=database,
        resolution_version=version, max_candidates=100,
    )


class Phase2BResolutionTests(unittest.TestCase):
    def test_fixture_matrix_v1(self):
        for fixture_id, (count, status) in V1_EXPECTED.items():
            with self.subTest(fixture=fixture_id):
                root, database, tmp = _build(FIXTURES[fixture_id])
                try:
                    env = _race(root, database, "race_may_parallel_v1")
                    self.assertEqual(len(env["candidates"]), count)
                    if status is not None:
                        self.assertEqual(
                            env["candidates"][0]["resolution_status"], status)
                finally:
                    tmp.cleanup()

    def test_gate_off_preserves_legacy_candidate_counts(self):
        for fixture_id, count in LEGACY_EXPECTED.items():
            with self.subTest(fixture=fixture_id):
                root, database, tmp = _build(FIXTURES[fixture_id])
                try:
                    env = _race(root, database, "legacy")
                    self.assertEqual(len(env["candidates"]), count)
                    for candidate in env["candidates"]:
                        self.assertEqual(candidate["resolution_status"], "ambiguous")
                        self.assertNotIn(
                            "resolution", candidate.get("metadata") or {})
                finally:
                    tmp.cleanup()

    def test_resolved_candidate_still_defers_in_mgs(self):
        root, database, tmp = _build(F01)
        try:
            env = _race(root, database, "race_may_parallel_v1")
            self.assertEqual(len(env["candidates"]), 1)
            candidate = env["candidates"][0]
            self.assertEqual(candidate["resolution_status"], "resolved")
            self.assertTrue(any(
                fact["decisive"]
                for fact in candidate["uncertain_facts"]
            ))
            self.assertEqual(evaluate_candidate(candidate, None)["verdict"], "DEFER")
        finally:
            tmp.cleanup()

    def test_partial_uncertainty_does_not_resolve(self):
        points = {
            "a1": {"event_type": "WRITE"},
            "a2": {"event_type": "WRITE"},
            "b1": {"event_type": "READ"},
            "b2": {"event_type": "READ"},
        }
        shadow = {
            "pairs": [
                {
                    "left": "a1", "right": "b1",
                    "state": "MAY", "reason": "interval_overlap",
                    "left_generations": [], "right_generations": [],
                },
                {
                    "left": "a2", "right": "b2",
                    "state": "UNKNOWN", "reason": "generation_unknown",
                    "left_generations": [], "right_generations": [],
                },
                {
                    "left": "a1", "right": "b2",
                    "state": "NOT", "reason": "pre_spawn",
                    "left_generations": [], "right_generations": [],
                },
                {
                    "left": "a2", "right": "b1",
                    "state": "NOT", "reason": "pre_spawn",
                    "left_generations": [], "right_generations": [],
                },
            ],
            "pair_status": {
                ("a1", "b1"): ("MAY", "interval_overlap"),
                ("a2", "b2"): ("UNKNOWN", "generation_unknown"),
                ("a1", "b2"): ("NOT", "pre_spawn"),
                ("a2", "b1"): ("NOT", "pre_spawn"),
            },
        }
        index = {
            "accesses": {
                event_id: {"limitation": []}
                for event_id in points
            },
            "same": {},
            "different": {
                frozenset(("a1", "b1")): True,
                frozenset(("a2", "b2")): True,
            },
            "different_unprotected": {},
            "omitted": set(),
            "protects": {},
        }
        resolution = _race_resolution_v1(
            points, "A", "B", ("a1", "a2"), ("b1", "b2"),
            shadow, index, {},
        )
        self.assertEqual(resolution["state"], "ambiguous")
        self.assertEqual(resolution["pair_counts"]["certain"], 1)
        self.assertEqual(resolution["pair_counts"]["unresolved"], 1)

        shadow["pairs"][1]["state"] = "MAY"
        shadow["pair_status"][("a2", "b2")] = ("MAY", "interval_overlap")
        resolution = _race_resolution_v1(
            points, "A", "B", ("a1", "a2"), ("b1", "b2"),
            shadow, index, {},
        )
        self.assertEqual(resolution["state"], "resolved")

    def test_proxy_access_is_unknown(self):
        points = {
            "alloc": {"event_type": "ALLOC"},
            "read": {"event_type": "READ"},
        }
        self.assertEqual(
            _access_pair_state(points, "alloc", "read"),
            RACE_ACCESS_UNKNOWN,
        )

    def test_detach_and_conditional_join_are_published(self):
        for fixture_id in ("F14", "F15"):
            with self.subTest(fixture=fixture_id):
                root, database, tmp = _build(FIXTURES[fixture_id])
                try:
                    env = _race(root, database, "race_may_parallel_v1")
                    self.assertEqual(len(env["candidates"]), 1)
                    records = env["coverage"]["may_parallel_shadow"]["records"]
                    self.assertTrue(records)
                    self.assertEqual(records[0]["state"], "MAY")
                finally:
                    tmp.cleanup()

    def test_v1_is_deterministic(self):
        root, database, tmp = _build(F01)
        try:
            first = _race(root, database, "race_may_parallel_v1")
            second = _race(root, database, "race_may_parallel_v1")
            self.assertEqual(
                json.dumps(first["candidates"], sort_keys=True),
                json.dumps(second["candidates"], sort_keys=True),
            )
        finally:
            tmp.cleanup()

    def test_unknown_gate_rejected(self):
        root, database, tmp = _build(F01)
        try:
            with self.assertRaises(AnalysisRequestError):
                _race(root, database, "not-a-version")
        finally:
            tmp.cleanup()

    def test_more_than_audit_cap_all_certain_resolves(self):
        root, database, tmp = _build(MANY_OVERLAPPING_WORKERS)
        try:
            env = _race(root, database, "race_may_parallel_v1")
            self.assertEqual(len(env["candidates"]), 1)
            candidate = env["candidates"][0]
            self.assertEqual(candidate["resolution_status"], "resolved")
            resolution = candidate["metadata"]["resolution"]
            self.assertGreater(resolution["pair_counts"]["total"], 64)
            self.assertEqual(
                resolution["pair_counts"]["certain"],
                resolution["pair_counts"]["total"],
            )
            self.assertTrue(resolution["pairs_truncated"])
            self.assertLessEqual(len(resolution["pairs"]), 64)
        finally:
            tmp.cleanup()

    def test_more_than_audit_cap_all_not_filters(self):
        root, database, tmp = _build(MANY_ORDERED_WORKERS)
        try:
            env = _race(root, database, "race_may_parallel_v1")
            self.assertEqual(len(env["candidates"]), 0)
            coverage = env["coverage"]["race_resolution_v1"]
            self.assertGreater(coverage["pairs"]["total"], 64)
            self.assertEqual(coverage["candidates"].get("filtered"), 1)
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
