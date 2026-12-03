"""TI-03/04/06/08/09 (W2, issue-pilot #165): targeted local write.

Covers the frozen contract TI_W2_IMPLEMENTATION_CONTRACT.md §9:
parity (local == fresh full), failure-injection rollback + auto full
fallback, threshold fallback (ratio > 0.5 and the 0-lever), idempotent
replay, strategy-change fallback, mixed-generation query visibility, and
TI-08 observability envelope.
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from provenlattice.graph import full_index
from provenlattice.identity import repository_id
from provenlattice.incremental import (
    LOCAL_WRITE_FALLBACK_RATIO,
    _compute_local_write_set,
    incremental_update,
)
from provenlattice.knowledge import index_knowledge
from provenlattice.query import GraphQuery
from provenlattice.shard import StructuralShardStrategy
from provenlattice.storage import SQLiteStorage


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def build_fixture(root: Path, count: int = 20) -> None:
    """A multi-shard repo large enough that small changes stay under the
    0.5 write ratio: count files spread over count/4 directories, each file
    making one cross-file call so raw_references is realistically populated."""
    for index in range(count):
        group = index // 4
        name = f"f{index}"
        callee = f"f{(index + 1) % count}"
        write(
            root / f"pkg{group}" / f"{name}.py",
            f"def {name}():\n    return {callee}()\n",
        )


def table_state(database: Path) -> dict[str, dict]:
    """All code-layer tables. `generation` (row last-write bookkeeping,
    TI-06) and `boundary_dirty` (delta-reporting artifact of the build call,
    differs between incremental and fresh builds by design) are excluded."""
    connection = sqlite3.connect(database)
    connection.row_factory = sqlite3.Row
    state: dict[str, dict] = {}
    for table, key in (
        ("files", "file_id"), ("file_state", "file_id"), ("nodes", "id"),
        ("edges", "id"), ("shard_edges", "edge_id"),
        ("raw_references", "id"), ("shards", "shard_id"),
    ):
        rows = {}
        for row in connection.execute(f"SELECT * FROM {table}"):
            item = dict(row)
            item.pop("generation", None)
            item.pop("boundary_dirty", None)
            rows[item[key]] = item
        state[table] = rows
    connection.close()
    return state


def assert_parity(test: unittest.TestCase, local_db: Path, fresh_db: Path) -> None:
    local = table_state(local_db)
    fresh = table_state(fresh_db)
    for table in local:
        test.assertEqual(
            set(local[table]), set(fresh[table]),
            f"id sets differ in {table}",
        )
        for key in local[table]:
            test.assertEqual(
                local[table][key], fresh[table][key],
                f"row content differs in {table}: {key}",
            )


def knowledge_ids(database: Path) -> tuple[set[str], set[str]]:
    connection = sqlite3.connect(database)
    try:
        nodes = {
            row[0] for row in connection.execute(
                "SELECT id FROM nodes "
                "WHERE json_extract(metadata,'$.layer')='knowledge'"
            )
        }
        edges = {
            row[0] for row in connection.execute(
                "SELECT id FROM edges "
                "WHERE json_extract(metadata,'$.layer')='knowledge'"
            )
        }
    finally:
        connection.close()
    return nodes, edges


class LocalWriteParityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "repo"
        build_fixture(self.root)
        self.database = Path(self.temp.name) / "graph.db"
        full_index(self.root, self.database)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _fresh_db(self, fresh_path: Path) -> None:
        full_index(self.root, fresh_path)

    def test_modify_file_local_write_matches_fresh_full(self) -> None:
        write(
            self.root / "pkg0" / "f0.py",
            "def f0():\n    return 42\n\ndef f0_helper():\n    return f0()\n",
        )
        result = incremental_update(self.root, self.database)
        self.assertTrue(result["changed"])
        self.assertEqual(result["write_mode"], "local")
        self.assertIsNone(result["fallback_reason"])
        self.assertIn("phases", result)
        self.assertIn("peak_rss_mb", result)
        fresh_db = Path(self.temp.name) / "fresh.db"
        self._fresh_db(fresh_db)
        assert_parity(self, self.database, fresh_db)

    def test_local_write_preserves_knowledge_layer(self) -> None:
        write(
            self.root / "docs" / "spec.md",
            "# Spec\n\n## REQ-TEST-001 f0 exists\n\nImplemented by [symbol:f0].\n",
        )
        index_knowledge(self.root, self.database)
        before = knowledge_ids(self.database)
        self.assertTrue(before[0], "the fixture must publish knowledge nodes")
        self.assertTrue(before[1], "the fixture must publish knowledge edges")

        write(
            self.root / "pkg0" / "f0.py",
            "def f0():\n    return 42\n\ndef f0_helper():\n    return f0()\n",
        )
        result = incremental_update(self.root, self.database)
        self.assertEqual(result["write_mode"], "local")
        self.assertEqual(knowledge_ids(self.database), before,
                         "local write must not delete the knowledge layer")

        fresh_db = Path(self.temp.name) / "fresh.db"
        self._fresh_db(fresh_db)
        index_knowledge(self.root, fresh_db)
        self.assertEqual(knowledge_ids(fresh_db), before)
        assert_parity(self, self.database, fresh_db)

    def test_add_and_delete_files_match_fresh_full(self) -> None:
        write(self.root / "pkg1" / "added.py", "def added():\n    return 1\n")
        (self.root / "pkg0" / "f1.py").unlink()
        result = incremental_update(self.root, self.database)
        self.assertTrue(result["changed"])
        self.assertEqual(result["write_mode"], "local")
        fresh_db = Path(self.temp.name) / "fresh.db"
        self._fresh_db(fresh_db)
        assert_parity(self, self.database, fresh_db)

    def test_rename_as_delete_add_matches_fresh_full(self) -> None:
        (self.root / "pkg0" / "f2.py").rename(self.root / "pkg2" / "f2moved.py")
        result = incremental_update(self.root, self.database)
        self.assertTrue(result["changed"])
        self.assertEqual(result["write_mode"], "local")
        fresh_db = Path(self.temp.name) / "fresh.db"
        self._fresh_db(fresh_db)
        assert_parity(self, self.database, fresh_db)

    def test_cross_file_target_change_rewrites_caller(self) -> None:
        write(self.root / "pkg0" / "caller.py", "def caller():\n    return f3()\n")
        write(self.root / "pkg0" / "f3.py", "def f3():\n    return 3\n")
        incremental_update(self.root, self.database)
        # rename the callee -> caller's reference must be re-resolved
        write(self.root / "pkg0" / "f3.py", "def f3_renamed():\n    return 3\n")
        result = incremental_update(self.root, self.database)
        self.assertEqual(result["write_mode"], "local")
        fresh_db = Path(self.temp.name) / "fresh.db"
        self._fresh_db(fresh_db)
        assert_parity(self, self.database, fresh_db)

    def test_mixed_generation_still_queryable(self) -> None:
        write(self.root / "pkg0" / "f0.py", "def f0():\n    return 7\n")
        incremental_update(self.root, self.database)
        with GraphQuery(self.database) as query:
            status = query.status()
            self.assertGreater(status["data"]["counts"]["nodes"], 0)
            symbol = query.find_symbol("f0")
            self.assertEqual(len(symbol["data"]), 1)

    def test_no_change_fast_path_still_local_free(self) -> None:
        with mock.patch.object(
            SQLiteStorage, "snapshot_id_sets",
            side_effect=AssertionError("snapshot_id_sets must not run on fast path"),
        ):
            result = incremental_update(self.root, self.database)
        self.assertFalse(result["changed"])
        self.assertEqual(result["write_mode"], "none")


class SafetySwitchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "repo"
        build_fixture(self.root, count=20)
        self.database = Path(self.temp.name) / "graph.db"
        full_index(self.root, self.database)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_zero_threshold_forces_full_fallback(self) -> None:
        write(self.root / "pkg0" / "f0.py", "def f0():\n    return 9\n")
        with mock.patch(
            "provenlattice.incremental.LOCAL_WRITE_FALLBACK_RATIO", 0
        ):
            result = incremental_update(self.root, self.database)
        self.assertEqual(result["write_mode"], "full")
        self.assertEqual(result["fallback_reason"], "diff_ratio_over_threshold")
        fresh_db = Path(self.temp.name) / "fresh.db"
        full_index(self.root, fresh_db)
        assert_parity(self, self.database, fresh_db)

    def test_local_exception_rolls_back_then_full_retry(self) -> None:
        write(self.root / "pkg0" / "f0.py", "def f0():\n    return 9\n")
        with mock.patch.object(
            SQLiteStorage, "upsert_nodes",
            side_effect=RuntimeError("injected mid-transaction failure"),
        ) as mocked:
            result = incremental_update(self.root, self.database)
        self.assertEqual(result["write_mode"], "full")
        self.assertTrue(result["fallback_reason"].startswith("local_write_exception:"))
        mocked.assert_called_once()
        fresh_db = Path(self.temp.name) / "fresh.db"
        full_index(self.root, fresh_db)
        assert_parity(self, self.database, fresh_db)
        # generation pointer advanced exactly once by the successful retry
        with SQLiteStorage(self.database) as storage:
            self.assertEqual(storage.current_generation(repository_id(self.root)), 2)

    def test_failed_retry_raises_fail_closed(self) -> None:
        write(self.root / "pkg0" / "f0.py", "def f0():\n    return 9\n")
        with mock.patch.object(
            SQLiteStorage, "upsert_nodes",
            side_effect=RuntimeError("injected mid-transaction failure"),
        ), mock.patch.object(
            SQLiteStorage, "replace_snapshot",
            side_effect=RuntimeError("injected full-rebuild failure"),
        ):
            with self.assertRaises(RuntimeError):
                incremental_update(self.root, self.database)

    def test_strategy_change_triggers_full_fallback(self) -> None:
        # max_files=2 forces structural density-bucket splits, so shard ids
        # genuinely change vs the directory baseline.
        write(self.root / "pkg0" / "f0.py", "def f0():\n    return 9\n")
        strategy = StructuralShardStrategy(max_files=2)
        result = incremental_update(self.root, self.database, strategy=strategy)
        self.assertEqual(result["write_mode"], "full")
        self.assertEqual(result["fallback_reason"], "diff_ratio_over_threshold")
        fresh_db = Path(self.temp.name) / "fresh.db"
        full_index(self.root, fresh_db, strategy=strategy)
        assert_parity(self, self.database, fresh_db)


class WriteSetUnitTests(unittest.TestCase):
    """Idempotent replay + ratio computation on the pure write-set builder."""

    def test_apply_same_write_set_twice_converges(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "repo"
            build_fixture(root, count=20)
            database = Path(temp) / "graph.db"
            full_index(root, database)
            write(root / "pkg0" / "f0.py", "def f0():\n    return 9\n")
            captured: list = []
            original = SQLiteStorage.apply_local_update

            def recorder(self, **kwargs):
                captured.append(kwargs["write_set"])
                return original(self, **kwargs)

            with mock.patch.object(
                SQLiteStorage, "apply_local_update", recorder
            ):
                incremental_update(root, database)
            self.assertEqual(len(captured), 1)
            # replay the captured write set onto the same DB: data tables
            # must converge to the same state
            with SQLiteStorage(database) as storage:
                from provenlattice.models import Metrics
                storage.apply_local_update(
                    repo_id=repository_id(root), root=root,
                    generation=storage.current_generation(repository_id(root)) + 1,
                    mode="incremental-local",
                    write_set=captured[0], metrics=Metrics(),
                )
            fresh_db = Path(temp) / "fresh.db"
            full_index(root, fresh_db)
            assert_parity(self, database, fresh_db)

    def test_ratio_math(self) -> None:
        write_set, ratios = _compute_local_write_set(
            repo_id="repo", changed_paths={"a.py"}, deleted_paths=set(),
            changed_file_ids={"file:x"}, affected_reference_ids=set(),
            added_node_ids=set(), deleted_node_ids=set(), updated_node_ids=set(),
            added_edge_ids=set(), deleted_edge_ids=set(),
            old_references={"ref:1": {"id": "ref:1", "file_id": "file:y",
                                      "resolved_symbol_id": None}},
            old_boundary_edges={},
            new_references=[],
            new_nodes={}, new_edges={}, files=[], shards=[],
            updated_shards=set(), old_shard_ids=set(),
            old_row_counts={"files": 10, "file_state": 10, "nodes": 10,
                            "edges": 10, "raw_references": 10, "shards": 2},
            generation=2,
        )
        self.assertEqual(ratios["files"], 0.0)
        self.assertIn("nodes", ratios)


if __name__ == "__main__":
    unittest.main()
