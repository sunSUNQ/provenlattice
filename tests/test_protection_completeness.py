"""PILOT-07: protection completeness for opaque/cross-function locks.

The producer must not report a no-lock access as UNPROTECTED when an opaque
call could have acquired a lock the analysis did not model. A fresh observed
blocking acquisition starts a new interval, so a later access protected by that
lock is not tainted by an opaque call outside the interval. F01 (no opaque
call) must stay UNPROTECTED; F02/F06 complete same-lock bundles stay PROTECTED;
F09/F10 become UNKNOWN; publication and MGS remain unchanged.
"""

import tempfile
import unittest
from pathlib import Path

from provenlattice.analysis_concurrency_context import query_access_lockset
from provenlattice.defect_query import query_defect_candidates
from provenlattice.evidence_projection.candidate_suggest import evaluate_candidate
from provenlattice.graph import full_index
from provenlattice.orchestrator import analyze_scope


F01 = r"""
#include <pthread.h>
int shared_counter;
void *worker(void *arg) {
    (void)arg;
    shared_counter++;
    return 0;
}
int main(void) {
    pthread_t t;
    pthread_create(&t, 0, worker, 0);
    shared_counter++;
    pthread_join(t, 0);
    return 0;
}
"""

F02 = r"""
#include <pthread.h>
pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
int shared_counter;
void *worker(void *arg) {
    (void)arg;
    pthread_mutex_lock(&lock);
    shared_counter++;
    pthread_mutex_unlock(&lock);
    return 0;
}
int main(void) {
    pthread_t t;
    pthread_create(&t, 0, worker, 0);
    pthread_mutex_lock(&lock);
    shared_counter++;
    pthread_mutex_unlock(&lock);
    pthread_join(t, 0);
    return 0;
}
"""

F06 = r"""
#include <pthread.h>
pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
pthread_cond_t ready_cv = PTHREAD_COND_INITIALIZER;
int ready;
int data;
void *consumer(void *arg) {
    (void)arg;
    pthread_mutex_lock(&lock);
    while (!ready) {
        pthread_cond_wait(&ready_cv, &lock);
    }
    int value = data;
    (void)value;
    pthread_mutex_unlock(&lock);
    return 0;
}
int main(void) {
    pthread_t t;
    pthread_create(&t, 0, consumer, 0);
    pthread_mutex_lock(&lock);
    data = 42;
    ready = 1;
    pthread_cond_signal(&ready_cv);
    pthread_mutex_unlock(&lock);
    pthread_join(t, 0);
    return 0;
}
"""

F09 = r"""
#include <pthread.h>
pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
int shared_counter;
extern void opaque_lock(void);
extern void opaque_unlock(void);
void *worker(void *arg) {
    (void)arg;
    opaque_lock();
    shared_counter++;
    opaque_unlock();
    return 0;
}
int main(void) {
    pthread_t t;
    pthread_create(&t, 0, worker, 0);
    opaque_lock();
    shared_counter++;
    opaque_unlock();
    pthread_join(t, 0);
    return 0;
}
"""

F10 = r"""
#include <pthread.h>
pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
int shared_counter;
static void lock_helper(void) { pthread_mutex_lock(&lock); }
static void unlock_helper(void) { pthread_mutex_unlock(&lock); }
void *worker(void *arg) {
    (void)arg;
    lock_helper();
    shared_counter++;
    unlock_helper();
    return 0;
}
int main(void) {
    pthread_t t;
    pthread_create(&t, 0, worker, 0);
    lock_helper();
    shared_counter++;
    unlock_helper();
    pthread_join(t, 0);
    return 0;
}
"""

OPAQUE_BEFORE = r"""
void opaque(void);
int shared;
void worker(void) {
    opaque();
    shared++;
}
"""

OPAQUE_AFTER = r"""
void opaque(void);
int shared;
void worker(void) {
    shared++;
    opaque();
}
"""

OPAQUE_OUTSIDE_LOCK = r"""
#include <pthread.h>
pthread_mutex_t m;
int shared;
void opaque(void);
void worker(void) {
    opaque();
    pthread_mutex_lock(&m);
    shared++;
    pthread_mutex_unlock(&m);
}
"""


_TEMP_DIRS: list[tempfile.TemporaryDirectory] = []


def _build(body: str) -> tuple[Path, Path]:
    tmp = tempfile.TemporaryDirectory()
    _TEMP_DIRS.append(tmp)
    root = Path(tmp.name) / "repo"
    database = Path(tmp.name) / "graph.db"
    path = root / "src" / "program.c"
    path.parent.mkdir(parents=True)
    path.write_text(body, encoding="utf-8")
    full_index(root, database)
    analyze_scope(root, "src", ("defect", "events", "sparse_cfg"), database=database)
    return root, database


def _lockset(body: str, subject: str) -> list[dict]:
    root, database = _build(body)
    return [
        record for record in query_access_lockset(
            root, file_path="src/program.c", database=database
        )["access_locksets"]
        if record["subject"] == subject and record["event_type"] == "WRITE"
    ]


def _race(body: str) -> dict:
    root, database = _build(body)
    return query_defect_candidates(
        root, defect_type="race_condition", database=database)


class ProtectionCompletenessTests(unittest.TestCase):
    def test_f01_stays_unprotected_without_opaque_calls(self):
        env = _race(F01)
        self.assertEqual(len(env["candidates"]), 1)
        candidate = env["candidates"][0]
        facts = [
            fact for fact in candidate["uncertain_facts"]
            if fact["fact"] == "PROTECTED_BY"
        ]
        self.assertTrue(all(fact["status"] == "resolved" for fact in facts))
        self.assertTrue(all(
            record["limitation"] == []
            for record in candidate["evidence_v2"]["lock"]["access_locksets"]
        ))

    def test_f02_complete_same_lock_is_protected(self):
        records = _lockset(F02, "shared_counter")
        self.assertTrue(records)
        self.assertTrue(all(record["held_locks"] == ["global:lock"] for record in records))
        self.assertTrue(all(record["limitation"] == [] for record in records))

    def test_f06_data_and_ready_are_protected(self):
        root, database = _build(F06)
        records = query_access_lockset(
            root, file_path="src/program.c", database=database
        )["access_locksets"]
        for subject in ("data", "ready"):
            selected = [
                record for record in records
                if record["subject"] == subject and record["event_type"] in {"READ", "WRITE"}
            ]
            self.assertTrue(selected, subject)
            self.assertTrue(all(
                record["held_locks"] == ["global:lock"] for record in selected
            ), subject)
            self.assertTrue(all(record["limitation"] == [] for record in selected), subject)

    def test_f09_opaque_lock_is_unknown_not_unprotected(self):
        env = _race(F09)
        self.assertEqual(len(env["candidates"]), 1)
        candidate = env["candidates"][0]
        self.assertEqual(candidate["resolution_status"], "ambiguous")
        self.assertTrue(any(
            fact["fact"] == "PROTECTED_BY" and fact["status"] == "ambiguous"
            for fact in candidate["uncertain_facts"]
        ))
        self.assertTrue(all(
            "cross_function_call" in record["limitation"]
            for record in candidate["evidence_v2"]["lock"]["access_locksets"]
        ))
        self.assertEqual(evaluate_candidate(candidate, None)["verdict"], "DEFER")

    def test_f10_cross_function_lock_is_unknown_not_unprotected(self):
        env = _race(F10)
        self.assertEqual(len(env["candidates"]), 1)
        candidate = env["candidates"][0]
        self.assertEqual(candidate["resolution_status"], "ambiguous")
        self.assertTrue(any(
            fact["fact"] == "PROTECTED_BY" and fact["status"] == "ambiguous"
            for fact in candidate["uncertain_facts"]
        ))
        self.assertTrue(all(
            "cross_function_call" in record["limitation"]
            for record in candidate["evidence_v2"]["lock"]["access_locksets"]
        ))
        self.assertEqual(evaluate_candidate(candidate, None)["verdict"], "DEFER")

    def test_opaque_call_position_and_fresh_lock_reset(self):
        before = _lockset(OPAQUE_BEFORE, "shared")
        self.assertEqual(before[0]["limitation"], ["cross_function_call"])
        after = _lockset(OPAQUE_AFTER, "shared")
        self.assertEqual(after[0]["limitation"], [])

        outside = _lockset(OPAQUE_OUTSIDE_LOCK, "shared")
        self.assertEqual(outside[0]["held_locks"], ["global:m"])
        self.assertEqual(outside[0]["limitation"], [])

    def test_candidate_count_unchanged_for_protection_fixtures(self):
        counts = {
            "F01": len(_race(F01)["candidates"]),
            "F02": len(_race(F02)["candidates"]),
            "F06": len(_race(F06)["candidates"]),
            "F09": len(_race(F09)["candidates"]),
            "F10": len(_race(F10)["candidates"]),
        }
        self.assertEqual(counts, {"F01": 1, "F02": 0, "F06": 0, "F09": 1, "F10": 1})


if __name__ == "__main__":
    unittest.main()
