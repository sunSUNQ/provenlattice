"""PILOT-06 Phase 2A: MAY_PARALLEL shadow and lifecycle soundness.

These tests pin the shadow-only lifecycle evaluator added for PILOT-06. The
candidate publication and MGS paths are deliberately unchanged; the assertions
below therefore check both the new shadow state and the frozen candidate counts.
"""

import tempfile
import unittest
from pathlib import Path

from provenlattice.defect_query import query_defect_candidates
from provenlattice.evidence_projection.candidate_suggest import evaluate_candidate
from provenlattice.graph import full_index
from provenlattice.orchestrator import analyze_scope

F01 = '#include <pthread.h>\n\nint shared_counter;\n\nvoid *worker(void *arg) {\n    (void)arg;\n    shared_counter++;\n    return 0;\n}\n\nint main(void) {\n    pthread_t t;\n    pthread_create(&t, 0, worker, 0);\n    shared_counter++;\n    pthread_join(t, 0);\n    return 0;\n}\n'

F02 = '#include <pthread.h>\n\npthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;\nint shared_counter;\n\nvoid *worker(void *arg) {\n    (void)arg;\n    pthread_mutex_lock(&lock);\n    shared_counter++;\n    pthread_mutex_unlock(&lock);\n    return 0;\n}\n\nint main(void) {\n    pthread_t t;\n    pthread_create(&t, 0, worker, 0);\n    pthread_mutex_lock(&lock);\n    shared_counter++;\n    pthread_mutex_unlock(&lock);\n    pthread_join(t, 0);\n    return 0;\n}\n'

F06 = '#include <pthread.h>\n\npthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;\npthread_cond_t ready_cv = PTHREAD_COND_INITIALIZER;\nint ready;\nint data;\n\nvoid *consumer(void *arg) {\n    (void)arg;\n    pthread_mutex_lock(&lock);\n    while (!ready) {\n        pthread_cond_wait(&ready_cv, &lock);\n    }\n    int value = data;\n    (void)value;\n    pthread_mutex_unlock(&lock);\n    return 0;\n}\n\nint main(void) {\n    pthread_t t;\n    pthread_create(&t, 0, consumer, 0);\n    pthread_mutex_lock(&lock);\n    data = 42;\n    ready = 1;\n    pthread_cond_signal(&ready_cv);\n    pthread_mutex_unlock(&lock);\n    pthread_join(t, 0);\n    return 0;\n}\n'

F07 = '#include <pthread.h>\n\nint shared_counter;\n\nvoid *worker(void *arg) {\n    (void)arg;\n    shared_counter++;\n    return 0;\n}\n\nint main(void) {\n    pthread_t t;\n    shared_counter++;              /* pre-spawn, ordered before worker exists */\n    pthread_create(&t, 0, worker, 0);\n    pthread_join(t, 0);\n    return 0;\n}\n'

F08 = '#include <pthread.h>\n\nint shared_counter;\n\nvoid *worker(void *arg) {\n    (void)arg;\n    shared_counter++;\n    return 0;\n}\n\nint main(void) {\n    pthread_t t;\n    pthread_create(&t, 0, worker, 0);\n    pthread_join(t, 0);\n    shared_counter++;              /* post-join, ordered after worker ends */\n    return 0;\n}\n'

F09 = '#include <pthread.h>\n\npthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;\nint shared_counter;\n\nextern void opaque_lock(void);\nextern void opaque_unlock(void);\n\nvoid *worker(void *arg) {\n    (void)arg;\n    opaque_lock();\n    shared_counter++;\n    opaque_unlock();\n    return 0;\n}\n\nint main(void) {\n    pthread_t t;\n    pthread_create(&t, 0, worker, 0);\n    opaque_lock();\n    shared_counter++;\n    opaque_unlock();\n    pthread_join(t, 0);\n    return 0;\n}\n'

F10 = '#include <pthread.h>\n\npthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;\nint shared_counter;\n\nstatic void lock_helper(void) {\n    pthread_mutex_lock(&lock);\n}\n\nstatic void unlock_helper(void) {\n    pthread_mutex_unlock(&lock);\n}\n\nvoid *worker(void *arg) {\n    (void)arg;\n    lock_helper();\n    shared_counter++;\n    unlock_helper();\n    return 0;\n}\n\nint main(void) {\n    pthread_t t;\n    pthread_create(&t, 0, worker, 0);\n    lock_helper();\n    shared_counter++;\n    unlock_helper();\n    pthread_join(t, 0);\n    return 0;\n}\n'

F09b = '#include <pthread.h>\npthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;\nint shared_counter;\nextern void opaque_call(void);\nvoid *worker(void *arg) {\n    (void)arg;\n    pthread_mutex_lock(&lock);\n    opaque_call();\n    shared_counter++;\n    pthread_mutex_unlock(&lock);\n    return 0;\n}\nint main(void) {\n    pthread_t t;\n    pthread_create(&t, 0, worker, 0);\n    pthread_mutex_lock(&lock);\n    opaque_call();\n    shared_counter++;\n    pthread_mutex_unlock(&lock);\n    pthread_join(t, 0);\n    return 0;\n}\n'

F11 = '#include <pthread.h>\nint shared_counter;\nvoid *worker_a(void *arg) { (void)arg; shared_counter = 1; return 0; }\nvoid *worker_b(void *arg) { (void)arg; shared_counter = 2; return 0; }\nint main(void) {\n    pthread_t a, b;\n    pthread_create(&a, 0, worker_a, 0);\n    pthread_create(&b, 0, worker_b, 0);\n    pthread_join(a, 0);\n    pthread_join(b, 0);\n    return 0;\n}\n'

F12 = '#include <pthread.h>\nint shared_counter;\nvoid *worker(void *arg) { (void)arg; shared_counter = 1; return 0; }\nint main(void) {\n    pthread_t t;\n    pthread_create(&t, 0, worker, 0);\n    pthread_join(t, 0);\n    shared_counter = 2;          /* ordered after the first worker */\n    pthread_create(&t, 0, worker, 0);\n    pthread_join(t, 0);\n    shared_counter = 3;          /* ordered after the second worker */\n    return 0;\n}\n'

F13 = '#include <pthread.h>\nint shared_counter;\nvoid *inner(void *arg) { (void)arg; shared_counter = 1; return 0; }\nvoid *outer(void *arg) {\n    (void)arg;\n    pthread_t t;\n    pthread_create(&t, 0, inner, 0);\n    pthread_join(t, 0);\n    return 0;\n}\nint main(void) {\n    pthread_t t;\n    pthread_create(&t, 0, outer, 0);\n    pthread_join(t, 0);\n    shared_counter = 2;          /* transitive post-join if outer joined inner */\n    return 0;\n}\n'

F14 = '#include <pthread.h>\nint shared_counter;\nvoid *worker(void *arg) { (void)arg; shared_counter = 1; return 0; }\nint main(void) {\n    pthread_t t;\n    pthread_create(&t, 0, worker, 0);\n    pthread_detach(t);\n    shared_counter = 2;          /* detach does NOT terminate the worker */\n    return 0;\n}\n'

F15 = '#include <pthread.h>\nint shared_counter;\nvoid *worker(void *arg) { (void)arg; shared_counter = 1; return 0; }\nint main(void) {\n    pthread_t t;\n    pthread_create(&t, 0, worker, 0);\n    if (shared_counter) {\n        pthread_join(t, 0);\n    }\n    shared_counter = 2;          /* join may not have executed */\n    return 0;\n}\n'

F16 = '#include <pthread.h>\npthread_t g_thread;\nint shared_counter;\nvoid *worker(void *arg) { (void)arg; shared_counter = 1; return 0; }\nvoid start_worker(void) { pthread_create(&g_thread, 0, worker, 0); }\nint main(void) {\n    start_worker();\n    pthread_join(g_thread, 0);\n    shared_counter = 2;          /* spawn and join are in different methods */\n    return 0;\n}\n'

F17 = '#include <pthread.h>\nint shared_counter;\nvoid *worker(void *arg) { (void)arg; shared_counter = 1; return 0; }\nint main(void) {\n    pthread_t t;\n    void *(*entry)(void *) = worker;\n    pthread_create(&t, 0, entry, 0);\n    pthread_join(t, 0);\n    shared_counter = 2;\n    return 0;\n}\n'

F18 = '#include <pthread.h>\nint shared_counter;\nvoid *worker_a(void *arg) { (void)arg; shared_counter = 1; return 0; }\nvoid *worker_b(void *arg) { (void)arg; shared_counter = 2; return 0; }\nint main(void) {\n    pthread_t a, b;\n    pthread_create(&a, 0, worker_a, 0);\n    pthread_join(a, 0);\n    pthread_create(&b, 0, worker_b, 0);\n    pthread_join(b, 0);\n    return 0;\n}\n'

FIXTURES = {
    'F01': F01,
    'F02': F02,
    'F06': F06,
    'F07': F07,
    'F08': F08,
    'F09': F09,
    'F10': F10,
    'F09b': F09b,
    'F11': F11,
    'F12': F12,
    'F13': F13,
    'F14': F14,
    'F15': F15,
    'F16': F16,
    'F17': F17,
    'F18': F18,
}

CASES = {
    'F01': ('MAY', 1, 0, {'published'}),
    'F02': ('MAY', 0, 0, {'same_lock'}),
    'F06': ('MAY', 0, 0, {'same_lock'}),
    'F07': ('NOT', 0, 0, {'pre_spawn_trim_drop'}),
    'F08': ('NOT', 0, 0, {'post_join_drop'}),
    'F09': ('MAY', 1, 0, {'published'}),
    'F09b': ('MAY', 1, 0, {'published'}),
    'F10': ('MAY', 1, 0, {'published'}),
    'F11': ('MAY', 1, 0, {'published'}),
    'F12': ('NOT', 1, 1, {'published'}),
    'F13': ('UNKNOWN', 1, 0, {'published'}),
    'F14': ('MAY', 0, 1, {'post_join_drop'}),
    'F15': ('MAY', 0, 1, {'post_join_drop'}),
    'F16': ('UNKNOWN', 1, 0, {'published', 'read_read'}),
    'F17': ('UNKNOWN', 1, 0, {'published'}),
    'F18': ('NOT', 1, 1, {'published'}),
}


def _env(body: str) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "repo"
        database = Path(tmp) / "graph.db"
        path = root / "src" / "program.c"
        path.parent.mkdir(parents=True)
        path.write_text(body, encoding="utf-8")
        full_index(root, database)
        analyze_scope(root, "src", ("defect",), database=database)
        return query_defect_candidates(
            root, defect_type="race_condition", database=database)


def _env_twice(body: str) -> tuple[dict, dict]:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "repo"
        database = Path(tmp) / "graph.db"
        path = root / "src" / "program.c"
        path.parent.mkdir(parents=True)
        path.write_text(body, encoding="utf-8")
        full_index(root, database)
        analyze_scope(root, "src", ("defect",), database=database)
        first = query_defect_candidates(
            root, defect_type="race_condition", database=database)
        second = query_defect_candidates(
            root, defect_type="race_condition", database=database)
        return first, second


def _shadow(env: dict) -> dict:
    return env["coverage"]["may_parallel_shadow"]


class ShadowLifecycleTests(unittest.TestCase):
    def test_fixture_shadow_states_and_frozen_publication(self):
        for fixture_id, (state, candidates, conflicts, dispositions) in CASES.items():
            with self.subTest(fixture=fixture_id):
                env = _env(FIXTURES[fixture_id])
                records = _shadow(env)["records"]
                states = {record["state"] for record in records}
                self.assertIn(state, states)
                self.assertEqual(len(env["candidates"]), candidates)
                self.assertEqual(_shadow(env)["conflict_count"], conflicts)
                self.assertEqual(
                    {record["legacy_disposition"] for record in records},
                    dispositions,
                )

    def test_detach_and_conditional_join_are_not_deterministic_not(self):
        for fixture_id in ("F14", "F15"):
            with self.subTest(fixture=fixture_id):
                env = _env(FIXTURES[fixture_id])
                shadow = _shadow(env)
                self.assertEqual(shadow["state_counts"].get("MAY"), 1)
                self.assertEqual(shadow["conflict_count"], 1)
                # The legacy byte filter still drops the candidate: the shadow
                # reports the unsound disposition instead of overwriting it.
                self.assertEqual(len(env["candidates"]), 0)
                self.assertEqual(
                    shadow["records"][0]["legacy_disposition"],
                    "post_join_drop",
                )
                evidence = shadow["records"][0]["evidence"][0]
                if fixture_id == "F14":
                    self.assertIn(
                        "DETACHED",
                        [generation["state"] for generation in evidence["left_generations"]],
                    )
                else:
                    self.assertEqual(evidence["reason"], "inside_interval")

    def test_handle_reuse_and_disjoint_workers_are_not_may(self):
        for fixture_id in ("F12", "F18"):
            with self.subTest(fixture=fixture_id):
                env = _env(FIXTURES[fixture_id])
                shadow = _shadow(env)
                self.assertEqual(shadow["state_counts"].get("NOT"), 1)
                self.assertEqual(shadow["conflict_count"], 1)
                self.assertEqual(len(env["candidates"]), 1)

    def test_nested_cross_function_and_unresolved_entry_are_unknown(self):
        for fixture_id in ("F13", "F16", "F17"):
            with self.subTest(fixture=fixture_id):
                env = _env(FIXTURES[fixture_id])
                states = {
                    record["state"] for record in _shadow(env)["records"]
                }
                self.assertEqual(states, {"UNKNOWN"})
                self.assertEqual(len(env["candidates"]), 1)

    def test_unconditional_pre_spawn_and_post_join_are_not(self):
        for fixture_id in ("F07", "F08"):
            with self.subTest(fixture=fixture_id):
                env = _env(FIXTURES[fixture_id])
                shadow = _shadow(env)
                self.assertEqual(shadow["state_counts"].get("NOT"), 1)
                self.assertEqual(shadow["conflict_count"], 0)
                self.assertEqual(len(env["candidates"]), 0)

    def test_overlapping_workers_are_may(self):
        env = _env(FIXTURES["F11"])
        self.assertEqual(_shadow(env)["state_counts"].get("MAY"), 1)
        self.assertEqual(len(env["candidates"]), 1)

    def test_f01_shadow_is_may_but_candidate_and_mgs_are_unchanged(self):
        env = _env(FIXTURES["F01"])
        shadow = _shadow(env)
        self.assertEqual(shadow["state_counts"].get("MAY"), 1)
        self.assertEqual(shadow["conflict_count"], 0)
        self.assertEqual(len(env["candidates"]), 1)
        candidate = env["candidates"][0]
        self.assertEqual(candidate["resolution_status"], "ambiguous")
        result = evaluate_candidate(candidate, None)
        self.assertEqual(result["verdict"], "DEFER")
        self.assertEqual(result["decision_reason"], "defer_missing_evidence")

    def test_shadow_is_deterministic(self):
        first, second = _env_twice(FIXTURES["F12"])
        self.assertEqual(_shadow(first), _shadow(second))

    def test_shadow_records_are_bounded_and_diagnostic(self):
        env = _env(FIXTURES["F01"])
        shadow = _shadow(env)
        self.assertFalse(shadow["records_truncated"])
        self.assertLessEqual(len(shadow["records"]), 200)
        self.assertIn("legacy_disposition_counts", shadow)
        self.assertIn("conflict_count", shadow)


if __name__ == "__main__":
    unittest.main()
