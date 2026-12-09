"""Race fact representation: ACCESS_KIND and PROTECTED_BY states.

PILOT-04 / issue #184. These tests pin the two minimal representation fixes
without changing candidate resolution, MAY_PARALLEL, race publication, MGS,
Fact Slice, or IR:

* ACCESS_KIND is RESOLVED only when both sides read real READ/WRITE events.
* PROTECTED_BY is PROTECTED / UNPROTECTED / UNKNOWN over the producer's
  existing access-locksets, SAME_LOCK / DIFFERENT_LOCK, PROTECTS, omission,
  limitation, and acquire-mode facts. An empty held-lockset or a missing
  relation is never, by itself, UNPROTECTED.
"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from provenlattice.defect import (
    AMBIGUOUS,
    PROTECTION_PROTECTED,
    PROTECTION_UNKNOWN,
    PROTECTION_UNPROTECTED,
    RESOLVED,
    _access_kind_uncertainty,
    _race_bundle_protection,
    _race_fact_index,
    _race_pair_protection,
)
from provenlattice.defect_query import query_defect_candidates
from provenlattice.graph import full_index
from provenlattice.orchestrator import analyze_scope


def write(root: Path, relative: str, value: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(value.encode("utf-8"))


def _races(body: str, filename: str = "src/t.c") -> list[dict]:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "repo"
        database = Path(tmp) / "graph.db"
        write(root, filename, body)
        full_index(root, database)
        analyze_scope(root, "src", ("defect",), database=database)
        env = query_defect_candidates(
            root, defect_type="race_condition", database=database)
        assert env["status"] == "available", env.get("reason")
        return [c for c in env["candidates"] if c["query"] == "race_condition"]


def _record(event_id: str, held=(), limitations=()) -> dict:
    return {
        "access_event_id": event_id,
        "event_type": "WRITE",
        "owner": "o",
        "held_locks": list(held),
        "limitation": list(limitations),
        "candidate_state": "ambiguous",
    }


def _index(records, relations) -> dict:
    return _race_fact_index({
        "access_locksets": records,
        "relations": list(relations),
    })


def _pair_state(
    index: dict,
    left_ids=("a",),
    right_ids=("b",),
    *,
    lock_modes=None,
    kind_a="write",
    kind_b="write",
) -> dict:
    left = _race_bundle_protection(left_ids, index)
    right = _race_bundle_protection(right_ids, index)
    return _race_pair_protection(
        left, right, index,
        owner_a="oa", owner_b="ob",
        kind_a=kind_a, kind_b=kind_b,
        lock_modes=lock_modes or {},
    )


class AccessKindRepresentationTests(unittest.TestCase):
    def test_both_sides_decided_is_resolved(self):
        fact = _access_kind_uncertainty(True, True, "write", "write")
        self.assertEqual(fact["fact"], "ACCESS_KIND")
        self.assertEqual(fact["status"], RESOLVED)
        self.assertTrue(fact["decisive"])
        self.assertIn("READ/WRITE events", fact["detail"])

    def test_one_proxy_side_stays_ambiguous(self):
        fact = _access_kind_uncertainty(True, False, "write", "read")
        self.assertEqual(fact["status"], AMBIGUOUS)
        self.assertIn("syntactic proxy", fact["detail"])

    def test_both_proxy_sides_stay_ambiguous(self):
        fact = _access_kind_uncertainty(False, False, "write", "read")
        self.assertEqual(fact["status"], AMBIGUOUS)
        self.assertIn("syntactically", fact["detail"])


class ProtectionStateRepresentationTests(unittest.TestCase):
    def test_protected_needs_same_lock_puts_and_mode(self):
        index = _index(
            [_record("a", ("m",)), _record("b", ("m",))],
            [
                {"relation": "PROTECTS", "access_event_id": "a", "lock": "m"},
                {"relation": "PROTECTS", "access_event_id": "b", "lock": "m"},
                {
                    "relation": "SAME_LOCK",
                    "access_event_ids": ["a", "b"],
                    "locks": ["m"],
                },
            ],
        )
        state = _pair_state(index, lock_modes={
            ("oa", "m"): frozenset({"exclusive"}),
            ("ob", "m"): frozenset({"exclusive"}),
        })
        self.assertEqual(state["state"], PROTECTION_PROTECTED)
        self.assertEqual(state["locks"], ("m",))
        self.assertEqual(
            set(state["relations"]), {"SAME_LOCK", "PROTECTS"})

    def test_a09a_complete_same_lock_bundle_is_protected(self):
        # A09a, defect-query bundle: F06's `data`/`ready` accesses carry a
        # complete held-lockset, PROTECTS, and SAME_LOCK. The data-access
        # protection state is PROTECTED. This says nothing about whether the
        # condition-variable WAIT/SIGNAL happens-before is complete.
        index = _index(
            [_record("a", ("m",)), _record("b", ("m",))],
            [
                {"relation": "PROTECTS", "access_event_id": "a", "lock": "m"},
                {"relation": "PROTECTS", "access_event_id": "b", "lock": "m"},
                {
                    "relation": "SAME_LOCK",
                    "access_event_ids": ["a", "b"],
                    "locks": ["m"],
                },
            ],
        )
        state = _pair_state(index, lock_modes={
            ("oa", "m"): frozenset({"exclusive"}),
            ("ob", "m"): frozenset({"exclusive"}),
        })
        self.assertEqual(state["state"], PROTECTION_PROTECTED)

    def test_a09b_profile_limitation_degrades_same_lock_bundle(self):
        # A09b, L5 profile bundle: the same lock facts plus the legacy
        # `cross_function_call` limitation cannot prove the data access is
        # protected. It must be UNKNOWN, and that UNKNOWN is about the data
        # access, not a claim about condvar WAIT/SIGNAL semantics.
        index = _index(
            [
                _record("a", ("m",), ("cross_function_call",)),
                _record("b", ("m",)),
            ],
            [
                {"relation": "PROTECTS", "access_event_id": "a", "lock": "m"},
                {"relation": "PROTECTS", "access_event_id": "b", "lock": "m"},
                {
                    "relation": "SAME_LOCK",
                    "access_event_ids": ["a", "b"],
                    "locks": ["m"],
                },
            ],
        )
        state = _pair_state(index, lock_modes={
            ("oa", "m"): frozenset({"exclusive"}),
            ("ob", "m"): frozenset({"exclusive"}),
        })
        self.assertEqual(state["state"], PROTECTION_UNKNOWN)
        self.assertIn("cross_function_call", state["limitations"])

    def test_different_lock_is_unprotected(self):
        index = _index(
            [_record("a"), _record("b")],
            [{
                "relation": "DIFFERENT_LOCK",
                "access_event_ids": ["a", "b"],
                "unprotected": True,
            }],
        )
        state = _pair_state(index)
        self.assertEqual(state["state"], PROTECTION_UNPROTECTED)
        self.assertTrue(state["unprotected"])
        self.assertEqual(state["relations"], ("DIFFERENT_LOCK",))
        self.assertEqual(state["locks"], ())

    def test_two_distinct_held_locks_are_still_unprotected(self):
        # The producer sets `unprotected=False` when both sides hold a lock,
        # but two distinct locks still give the shared object no common
        # protection. The positive DIFFERENT_LOCK relation is what carries the
        # fact; the boolean does not downgrade it to safe.
        index = _index(
            [_record("a", ("m1",)), _record("b", ("m2",))],
            [{
                "relation": "DIFFERENT_LOCK",
                "access_event_ids": ["a", "b"],
                "unprotected": False,
            }],
        )
        state = _pair_state(index)
        self.assertEqual(state["state"], PROTECTION_UNPROTECTED)
        self.assertFalse(state["unprotected"])

    def test_empty_held_locks_without_relation_is_unknown(self):
        # A10: `held_locks=[]` alone is not UNPROTECTED. Without an explicit
        # SAME_LOCK / DIFFERENT_LOCK fact the state has to stay UNKNOWN.
        index = _index([_record("a"), _record("b")], [])
        state = _pair_state(index)
        self.assertEqual(state["state"], PROTECTION_UNKNOWN)
        self.assertNotEqual(state["state"], PROTECTION_UNPROTECTED)

    def test_limitation_is_unknown(self):
        index = _index(
            [_record("a", limitations=("cross_function_call",)), _record("b")],
            [{
                "relation": "DIFFERENT_LOCK",
                "access_event_ids": ["a", "b"],
                "unprotected": True,
            }],
        )
        state = _pair_state(index)
        self.assertEqual(state["state"], PROTECTION_UNKNOWN)
        self.assertIn("cross_function_call", state["limitations"])

    def test_lock_identity_inexact_is_unknown(self):
        index = _index(
            [_record("a", ("m",), ("lock_identity_inexact",)), _record("b", ("m",))],
            [
                {
                    "relation": "SAME_LOCK",
                    "access_event_ids": ["a", "b"],
                    "locks": ["m"],
                },
            ],
        )
        state = _pair_state(index)
        self.assertEqual(state["state"], PROTECTION_UNKNOWN)
        self.assertIn("lock_identity_inexact", state["limitations"])

    def test_missing_access_record_is_unknown(self):
        index = _index([_record("a")], [])
        state = _pair_state(index, right_ids=("missing",))
        self.assertEqual(state["state"], PROTECTION_UNKNOWN)
        self.assertIn("incomplete", state["detail"])

    def test_omitted_unlock_is_unknown(self):
        index = _index(
            [_record("a", ("m",)), _record("b", ("m",))],
            [
                {"relation": "PROTECTS", "access_event_id": "a", "lock": "m"},
                {"relation": "PROTECTS", "access_event_id": "b", "lock": "m"},
                {
                    "relation": "SAME_LOCK",
                    "access_event_ids": ["a", "b"],
                    "locks": ["m"],
                },
                {
                    "relation": "UNLOCK_OMITTED_ON_PATH",
                    "access_event_id": "a", "lock": "m",
                },
            ],
        )
        state = _pair_state(index, lock_modes={
            ("oa", "m"): frozenset({"exclusive"}),
            ("ob", "m"): frozenset({"exclusive"}),
        })
        self.assertEqual(state["state"], PROTECTION_UNKNOWN)
        self.assertIn("UNLOCK_OMITTED_ON_PATH", state["detail"])

    def test_same_lock_on_one_pair_and_different_on_another_is_unknown(self):
        # A mixed relation set is as contradictory as a pair carrying both:
        # one cross-side pair says the shared lock serializes, another says it
        # does not. Nothing in that set proves protection for the whole pair.
        index = _index(
            [
                _record("a1", ("m",)),
                _record("a2", ("m",)),
                _record("b", ("m",)),
            ],
            [
                {"relation": "PROTECTS", "access_event_id": "a1", "lock": "m"},
                {"relation": "PROTECTS", "access_event_id": "a2", "lock": "m"},
                {"relation": "PROTECTS", "access_event_id": "b", "lock": "m"},
                {
                    "relation": "SAME_LOCK",
                    "access_event_ids": ["a1", "b"],
                    "locks": ["m"],
                },
                {
                    "relation": "DIFFERENT_LOCK",
                    "access_event_ids": ["a2", "b"],
                    "unprotected": False,
                },
            ],
        )
        state = _pair_state(
            index, left_ids=("a1", "a2"), right_ids=("b",))
        self.assertEqual(state["state"], PROTECTION_UNKNOWN)
        self.assertIn("disagree", state["detail"])

    def test_same_and_different_lock_conflict_is_unknown(self):
        index = _index(
            [_record("a", ("m",)), _record("b", ("m",))],
            [
                {"relation": "PROTECTS", "access_event_id": "a", "lock": "m"},
                {"relation": "PROTECTS", "access_event_id": "b", "lock": "m"},
                {
                    "relation": "SAME_LOCK",
                    "access_event_ids": ["a", "b"],
                    "locks": ["m"],
                },
                {
                    "relation": "DIFFERENT_LOCK",
                    "access_event_ids": ["a", "b"],
                    "unprotected": False,
                },
            ],
        )
        state = _pair_state(index)
        self.assertEqual(state["state"], PROTECTION_UNKNOWN)
        self.assertIn("disagree", state["detail"])

    def test_same_lock_without_mode_is_unknown(self):
        index = _index(
            [_record("a", ("m",)), _record("b", ("m",))],
            [
                {"relation": "PROTECTS", "access_event_id": "a", "lock": "m"},
                {"relation": "PROTECTS", "access_event_id": "b", "lock": "m"},
                {
                    "relation": "SAME_LOCK",
                    "access_event_ids": ["a", "b"],
                    "locks": ["m"],
                },
            ],
        )
        state = _pair_state(index)
        self.assertEqual(state["state"], PROTECTION_UNKNOWN)
        self.assertIn("acquire mode", state["detail"])

    def test_mixed_cross_pairs_are_unknown(self):
        records = [
            _record("a1"), _record("a2"), _record("b"),
        ]
        index = _index(
            records,
            [
                {
                    "relation": "DIFFERENT_LOCK",
                    "access_event_ids": ["a1", "b"],
                    "unprotected": True,
                },
                # a2/b has no relation at all.
            ],
        )
        state = _pair_state(
            index, left_ids=("a1", "a2"), right_ids=("b",))
        self.assertEqual(state["state"], PROTECTION_UNKNOWN)
        self.assertIn("no SAME_LOCK/DIFFERENT_LOCK relation", state["detail"])

    def test_unmentioned_pair_detail_is_hash_seed_stable(self):
        # Equal-size frozensets are incomparable, so sorting them directly
        # follows set iteration order. The candidate detail is part of the
        # query output and must not vary with PYTHONHASHSEED.
        script = r"""
from provenlattice.defect import (
    _race_bundle_protection,
    _race_fact_index,
    _race_pair_protection,
)
records = [
    {"access_event_id": event_id, "event_type": "WRITE",
     "held_locks": [], "limitation": []}
    for event_id in ("a1", "a2", "b1", "b2")
]
index = _race_fact_index({"access_locksets": records, "relations": []})
left = _race_bundle_protection(("a1", "a2"), index)
right = _race_bundle_protection(("b1", "b2"), index)
state = _race_pair_protection(
    left, right, index,
    owner_a="oa", owner_b="ob",
    kind_a="write", kind_b="write", lock_modes={},
)
print(state["detail"])
"""
        repo = Path(__file__).resolve().parents[1]
        base_env = os.environ.copy()
        base_env["PYTHONPATH"] = (
            str(repo / "src")
            + os.pathsep
            + base_env.get("PYTHONPATH", "")
        )
        details = set()
        for seed in ("1", "2", "3"):
            env = dict(base_env)
            env["PYTHONHASHSEED"] = seed
            proc = subprocess.run(
                [sys.executable, "-c", script],
                check=True, capture_output=True, text=True, env=env,
            )
            details.add(proc.stdout.strip())
        self.assertEqual(len(details), 1, details)
        self.assertEqual(
            details.pop(),
            "no SAME_LOCK/DIFFERENT_LOCK relation for "
            "a1/b1, a1/b2, a2/b1, a2/b2",
        )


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


class RaceFixtureRepresentationTests(unittest.TestCase):
    def test_f01_uncertain_facts_are_represented_without_confirming(self):
        races = _races(F01)
        self.assertEqual(len(races), 1)
        candidate = races[0]

        # The candidate stays ambiguous: MAY_PARALLEL and resolution are Phase 2.
        self.assertEqual(candidate["resolution_status"], AMBIGUOUS)

        uncertain = candidate["uncertain_facts"]
        access = [fact for fact in uncertain if fact["fact"] == "ACCESS_KIND"]
        self.assertEqual(len(access), 1)
        self.assertEqual(access[0]["status"], RESOLVED)

        protected_by = [
            fact for fact in uncertain if fact["fact"] == "PROTECTED_BY"
        ]
        self.assertEqual(len(protected_by), 2)
        for fact in protected_by:
            self.assertEqual(fact["status"], RESOLVED)
            self.assertEqual(fact["lock"], "")

        may_parallel = [
            fact for fact in uncertain if fact["fact"] == "MAY_PARALLEL"
        ]
        self.assertEqual(may_parallel[0]["status"], AMBIGUOUS)

        metadata = candidate["metadata"]
        self.assertEqual(metadata["protection_state"], PROTECTION_UNPROTECTED)
        evidence = metadata["protection_evidence"]
        self.assertEqual(evidence["relations"], ["DIFFERENT_LOCK"])
        self.assertTrue(evidence["unprotected"])
        self.assertEqual(evidence["limitations"], [])
        self.assertTrue(evidence["access_event_ids"])

    def test_f02_same_lock_still_publishes_no_candidate(self):
        self.assertEqual(_races(F02), [])


if __name__ == "__main__":
    unittest.main()
