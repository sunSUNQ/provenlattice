# TI-05 (W1, issue-pilot #164): targeted snapshot read methods.
# Guards the storage-side primitives used by incremental O1; the heavy
# delta-equivalence + parity verification runs on the dev machine (see
# D:\tasco\tasco-temp\issue-pilot\ti05_verify.py evidence).
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from provenlattice.graph import full_index
from provenlattice.storage import SQLiteStorage


class SnapshotReadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # One index build shared by the whole class: these tests are read-only
        # against the DB, and Windows CI is near the job time budget.
        cls.root = Path(__file__).parent / "fixture_cpp"
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db = Path(cls.tmp.name) / "codegraph.db"
        full_index(cls.root, cls.db)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def test_snapshot_id_sets_matches_full_snapshot_keys(self) -> None:
        with SQLiteStorage(self.db) as storage:
            for table in ("nodes", "edges"):
                ids = storage.snapshot_id_sets(table)
                rows = storage.snapshot_ids(table)
                self.assertEqual(ids, set(rows))

    def test_rows_by_ids_returns_matching_rows_only(self) -> None:
        with SQLiteStorage(self.db) as storage:
            all_ids = storage.snapshot_id_sets("nodes")
            sample = set(sorted(all_ids)[:5])
            rows = storage.rows_by_ids("nodes", sample)
            self.assertEqual(set(rows), sample)
            # empty request short-circuits
            self.assertEqual(storage.rows_by_ids("nodes", set()), {})

    def test_rows_by_file_ids_filters_by_file(self) -> None:
        with SQLiteStorage(self.db) as storage:
            file_ids = {
                row["file_id"]
                for row in storage.snapshot_ids("nodes").values()
                if row["file_id"] is not None
            }
            for file_id in sorted(file_ids)[:2]:
                rows = storage.rows_by_file_ids("nodes", {file_id})
                self.assertTrue(rows)
                self.assertTrue(all(row["file_id"] == file_id for row in rows))

    def test_boundary_edges_are_a_subset_of_all_edges(self) -> None:
        with SQLiteStorage(self.db) as storage:
            all_edge_ids = storage.snapshot_id_sets("edges")
            boundary = storage.boundary_edges()
            self.assertTrue(set(boundary) <= all_edge_ids)
            for row in boundary.values():
                metadata = row.get("metadata") or "{}"
                self.assertIn('"scope"', metadata)


if __name__ == "__main__":
    unittest.main()
