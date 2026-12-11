"""P1-00A: legacy lockset relation elision.

``build_access_lockset(..., include_relations=False)`` must keep the full
access_locksets but return no relations. ``build_race_scenarios`` uses that
mode for its legacy lockset; competing_access and candidates must stay
byte-identical to the include_relations=True projection.
"""

import tempfile
import unittest
from pathlib import Path

from tests.test_race_may_parallel_shadow import (
    F01, F09, F10, F11, F12, F14, F15,
)
from provenlattice.graph import full_index
from provenlattice.orchestrator import analyze_scope
from provenlattice.defect_query import query_defect_candidates
import provenlattice.defect_query as defect_query
import provenlattice.concurrency_race_scenarios as race_scenarios

LOCK_FREE_HELPER = r"""
#include <pthread.h>
pthread_mutex_t m = PTHREAD_MUTEX_INITIALIZER;
int shared;
static int helper(void) { return 1; }
void *worker(void *arg) {
    (void)arg;
    pthread_mutex_lock(&m);
    int v = helper();
    shared += v;
    pthread_mutex_unlock(&m);
    return 0;
}
int main(void) {
    pthread_t t;
    pthread_create(&t, 0, worker, 0);
    pthread_mutex_lock(&m);
    int v = helper();
    shared += v;
    pthread_mutex_unlock(&m);
    pthread_join(t, 0);
    return 0;
}
"""

SYNTHETIC_ENTRY = r"""
#include <pthread.h>
pthread_mutex_t m = PTHREAD_MUTEX_INITIALIZER;
int shared;
void *worker(void *arg) {
    (void)arg;
    pthread_mutex_lock(&m);
    shared++;
    pthread_mutex_unlock(&m);
    return 0;
}
int main(void) {
    pthread_t t;
    pthread_mutex_lock(&m);
    shared++;
    pthread_mutex_unlock(&m);
    pthread_create(&t, 0, worker, 0);
    pthread_join(t, 0);
    return 0;
}
"""

CALL_POSITION = r"""
#include <pthread.h>
pthread_mutex_t m = PTHREAD_MUTEX_INITIALIZER;
int shared;
int consume(int value) { return value + 1; }
void *worker(void *arg) {
    (void)arg;
    pthread_mutex_lock(&m);
    shared = consume(shared);
    pthread_mutex_unlock(&m);
    return 0;
}
int main(void) {
    pthread_t t;
    pthread_create(&t, 0, worker, 0);
    pthread_mutex_lock(&m);
    shared = consume(shared);
    pthread_mutex_unlock(&m);
    pthread_join(t, 0);
    return 0;
}
"""

FIXTURES = {
    "F01": F01,
    "F09": F09,
    "F10": F10,
    "F11": F11,
    "F12": F12,
    "F14": F14,
    "F15": F15,
    "LOCK_FREE_HELPER": LOCK_FREE_HELPER,
    "SYNTHETIC_ENTRY": SYNTHETIC_ENTRY,
    "CALL_POSITION": CALL_POSITION,
}


def _build(body):
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name) / "repo"
    database = Path(tmp.name) / "graph.db"
    path = root / "src" / "program.c"
    path.parent.mkdir(parents=True)
    path.write_text(body, encoding="utf-8")
    full_index(root, database)
    analyze_scope(root, "src", ("defect",), database=database)
    return root, database, tmp


def _run(root, database, *, force_relations=None):
    captured = {}
    original_lockset = race_scenarios.build_access_lockset
    original_scenario = defect_query.build_race_scenarios

    def lockset(*args, **kwargs):
        if force_relations is not None:
            kwargs = {**kwargs, "include_relations": force_relations}
        result = original_lockset(*args, **kwargs)
        captured["args"] = args
        captured["kwargs"] = kwargs
        captured["lockset"] = result
        return result

    def scenario(*args, **kwargs):
        result = original_scenario(*args, **kwargs)
        captured["scenario"] = result
        return result

    race_scenarios.build_access_lockset = lockset
    defect_query.build_race_scenarios = scenario
    try:
        env = query_defect_candidates(
            root, defect_type="race_condition", database=database,
            resolution_version="legacy", max_candidates=50,
        )
    finally:
        race_scenarios.build_access_lockset = original_lockset
        defect_query.build_race_scenarios = original_scenario
    return env, captured


class RelationElisionTests(unittest.TestCase):
    def test_false_keeps_access_locksets_and_drops_relations(self):
        for fixture_id, body in FIXTURES.items():
            with self.subTest(fixture=fixture_id):
                root, database, tmp = _build(body)
                try:
                    _env, captured = _run(root, database)
                    args = captured["args"]
                    kwargs = captured["kwargs"]
                    self.assertFalse(kwargs.get("include_relations", True))
                    false = captured["lockset"]
                    self.assertEqual(false["relations"], [])
                    true = race_scenarios.build_access_lockset(
                        *args, **{**kwargs, "include_relations": True})
                    self.assertEqual(
                        false["access_locksets"], true["access_locksets"])
                    self.assertEqual(
                        false["coverage"]["accesses"], true["coverage"]["accesses"])
                    self.assertEqual(
                        false["coverage"]["protected_accesses"],
                        true["coverage"]["protected_accesses"])
                    self.assertEqual(
                        false["coverage"]["unprotected_accesses"],
                        true["coverage"]["unprotected_accesses"])
                finally:
                    tmp.cleanup()

    def test_competing_access_and_candidates_equal(self):
        for fixture_id, body in FIXTURES.items():
            with self.subTest(fixture=fixture_id):
                root, database, tmp = _build(body)
                try:
                    normal_env, normal = _run(root, database)
                    true_env, true = _run(
                        root, database, force_relations=True)
                    normal_competing = normal["scenario"].get("competing_access") or ()
                    true_competing = true["scenario"].get("competing_access") or ()
                    self.assertEqual(normal_competing, true_competing)
                    self.assertEqual(
                        normal_env["candidates"], true_env["candidates"])
                finally:
                    tmp.cleanup()

    def test_default_is_include_relations_true(self):
        root, database, tmp = _build(F01)
        try:
            _env, captured = _run(root, database)
            args = captured["args"]
            kwargs = {k: v for k, v in captured["kwargs"].items()
                      if k != "include_relations"}
            default = race_scenarios.build_access_lockset(*args, **kwargs)
            explicit = race_scenarios.build_access_lockset(
                *args, **{**kwargs, "include_relations": True})
            self.assertEqual(default["relations"], explicit["relations"])
            self.assertTrue(default["relations"])
            self.assertEqual(
                default["access_locksets"], explicit["access_locksets"])
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
