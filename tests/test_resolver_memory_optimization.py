"""Regression coverage for resolver memory sharing and full/incremental parity."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

from provenlattice import resolver as resolver_module
from provenlattice.graph import full_index
from provenlattice.incremental import incremental_update
from provenlattice.models import RawReference
from provenlattice.resolver import CALL_KIND_VERSION, ReferenceResolver


def _normalized_rows(db_path: Path, table: str) -> set[tuple]:
    with closing(sqlite3.connect(db_path)) as db:
        columns = [row[1] for row in db.execute(f"PRAGMA table_info({table})")]
        columns = [column for column in columns if column != "generation"]
        rows = db.execute(f"SELECT {', '.join(columns)} FROM {table}").fetchall()
    return set(rows)


class ResolverMemoryOptimizationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "repo"
        self.root.mkdir()

    def write(self, relative: str, text: str) -> None:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def test_shared_reference_payloads_are_copy_on_write(self):
        resolver = ReferenceResolver()
        cache: dict[str, dict] = {}
        first = resolver._reference_metadata(None, cache)
        second = resolver._reference_metadata({}, cache)
        self.assertIs(first, second)
        self.assertEqual(first, {"call_kind_version": CALL_KIND_VERSION})

        custom_a = resolver._reference_metadata({"syntax": "call"}, cache)
        custom_b = resolver._reference_metadata({"syntax": "call"}, cache)
        self.assertIs(custom_a, custom_b)

        empty_a = resolver._candidate_ids([], "source:1", {})
        empty_b = resolver._candidate_ids([], "source:1", {})
        self.assertIs(empty_a, resolver_module._EMPTY_CANDIDATES)
        self.assertIs(empty_b, resolver_module._EMPTY_CANDIDATES)

        singleton_cache: dict[str, list[str]] = {}
        node = SimpleNamespace(id="symbol:1")
        single_a = resolver._candidate_ids([node], "source:1", {}, singleton_cache)
        single_b = resolver._candidate_ids([node], "source:2", {}, singleton_cache)
        self.assertIs(single_a, single_b)
        self.assertEqual(single_a, ["symbol:1"])
        self.assertIs(resolver._candidate_ids([node], "symbol:1", {}, singleton_cache),
                      resolver_module._EMPTY_CANDIDATES)

        symbols = {"symbol:target": SimpleNamespace(
            id="symbol:target", language="python", kind="Function",
            file_id="file:target", metadata={})}
        source = SimpleNamespace(id="symbol:source", language="java", file_id="file:source")
        record = RawReference(
            "reference:1", "repo", "file:source", "symbol:source", "target", "CALLS",
            None, 1, 1, "resolved", ["symbol:target"], "symbol:target",
            "unique_symbol_resolution", "tree_sitter_syntax", 0.75, 1,
            resolver_module._DEFAULT_REFERENCE_METADATA,
        )
        self.assertTrue(resolver._guard_call(record, source, symbols, set(), cache))
        self.assertEqual(record.status, "unresolved")
        self.assertEqual(record.metadata, {
            "call_kind_version": CALL_KIND_VERSION,
            "demote_reason": "language_incompatible",
        })
        self.assertEqual(resolver_module._DEFAULT_REFERENCE_METADATA,
                         {"call_kind_version": CALL_KIND_VERSION})

        custom_record = RawReference(
            "reference:2", "repo", "file:source", "symbol:source", "target", "CALLS",
            None, 1, 1, "resolved", ["symbol:target"], "symbol:target",
            "unique_symbol_resolution", "tree_sitter_syntax", 0.75, 1, custom_a,
        )
        self.assertTrue(resolver._guard_call(custom_record, source, symbols, set(), cache))
        self.assertEqual(custom_a, {"call_kind_version": CALL_KIND_VERSION, "syntax": "call"})
        self.assertEqual(custom_record.metadata["demote_reason"], "language_incompatible")

    def test_cross_language_filtering_preserves_shared_candidates_and_metadata(self):
        self.write("other.py", "def shared_cross():\n    pass\n")
        self.write("native.cpp", "namespace native_ns { void shared_cross() {} }\n")
        self.write("caller.py", "def run():\n    shared_cross()\n")
        self.write("Caller.java", "class Caller { void run() { shared_cross(); } }\n")
        self.write("Local.java",
                   "class Local { void local_fn() {} void run() { local_fn(); } }\n")
        db_path = self.root.parent / "graph.db"
        full_index(self.root, db_path)

        with closing(sqlite3.connect(db_path)) as db:
            db.row_factory = sqlite3.Row
            rows = {
                (row["path"], row["raw_name"]): dict(row)
                for row in db.execute(
                    "SELECT rr.*, f.path FROM raw_references rr "
                    "JOIN files f ON f.file_id = rr.file_id "
                    "WHERE rr.reference_type='CALLS'")
            }
            python_target = db.execute(
                "SELECT id FROM nodes WHERE language='python' AND name='shared_cross'"
            ).fetchone()[0]
            java_local = db.execute(
                "SELECT id FROM nodes WHERE language='java' AND name='local_fn'"
            ).fetchone()[0]

        python_row = rows[("caller.py", "shared_cross")]
        self.assertEqual(python_row["status"], "ambiguous")
        self.assertEqual(json.loads(python_row["candidate_symbols"]), [python_target])
        self.assertEqual(json.loads(python_row["metadata"])["demote_reason"],
                         "language_incompatible")

        java_row = rows[("Caller.java", "shared_cross")]
        self.assertEqual(java_row["status"], "unresolved")
        self.assertEqual(json.loads(java_row["candidate_symbols"]), [])
        self.assertEqual(json.loads(java_row["metadata"])["demote_reason"],
                         "language_incompatible")

        local_row = rows[("Local.java", "local_fn")]
        self.assertEqual(local_row["status"], "resolved")
        self.assertEqual(local_row["resolved_symbol_id"], java_local)
        local_metadata = json.loads(local_row["metadata"])
        self.assertEqual(local_metadata["call_kind_version"], CALL_KIND_VERSION)
        self.assertNotIn("demote_reason", local_metadata)

    def test_incremental_and_full_match_after_guard_demotion(self):
        self.write("other.py", "def shared_cross():\n    pass\n")
        self.write("native.cpp", "namespace native_ns { void shared_cross() {} }\n")
        self.write("caller.py", "def run():\n    shared_cross()\n")
        self.write("Caller.java", "class Caller { void run() { shared_cross(); } }\n")
        db_incremental = self.root.parent / "incremental.db"
        full_index(self.root, db_incremental)
        self.write("caller.py", "def run():\n    shared_cross()\n    extra()\n"
                   "def extra():\n    pass\n")
        incremental_update(self.root, db_incremental)

        db_full = self.root.parent / "full.db"
        full_index(self.root, db_full)
        for table in ("files", "nodes", "edges", "raw_references"):
            with self.subTest(table=table):
                self.assertEqual(
                    _normalized_rows(db_incremental, table),
                    _normalized_rows(db_full, table),
                )

    def test_multilanguage_stress_full_and_incremental_parity(self):
        names = ["process", "helper", "dispatch", "compute"]
        for index in range(40):
            common = names[index % len(names)]
            self.write(f"py/mod_{index}.py",
                       "import json\n"
                       f"def local_{index}_a(value):\n    return value\n"
                       f"def {common}(value):\n    return local_{index}_a(value)\n"
                       f"def run_{index}():\n    return {common}(1)\n")
            self.write(f"java/com/example/Case{index}.java",
                       "package com.example;\n"
                       f"class Case{index} {{ int {common}(int v) {{ return v; }} "
                       f"int run() {{ return {common}(1); }} }}\n")
            self.write(f"c/case_{index}.c",
                       f"static int local_{index}_a(int v) {{ return v; }}\n"
                       f"int {common}(int v) {{ return local_{index}_a(v); }}\n"
                       f"int run_{index}(void) {{ return {common}(1); }}\n")
            self.write(f"cpp/case_{index}.cc",
                       f"namespace n{index} {{\n"
                       f"int local_{index}_a(int v) {{ return v; }}\n"
                       f"int {common}(int v) {{ return local_{index}_a(v); }}\n"
                       f"int run_{index}() {{ return {common}(1); }}\n"
                       "}\n")
        db_incremental = self.root.parent / "stress_incremental.db"
        full_index(self.root, db_incremental)
        self.write("py/mod_0.py", "import json\n"
                   "def local_0_a(value):\n    return value + 1\n"
                   "def process(value):\n    return local_0_a(value)\n"
                   "def run_0():\n    return process(1)\n")
        incremental_update(self.root, db_incremental)
        db_full = self.root.parent / "stress_full.db"
        full_index(self.root, db_full)

        with closing(sqlite3.connect(db_full)) as db:
            file_rows = db.execute("SELECT language, count(*) FROM files GROUP BY language").fetchall()
            self.assertEqual(dict(file_rows),
                             {"c": 40, "cpp": 40, "java": 40, "python": 40})
            self.assertEqual(db.execute("SELECT count(*) FROM files").fetchone()[0], 160)
            node_ids = {row[0] for row in db.execute("SELECT id FROM nodes")}
            for candidate_json, resolved_id in db.execute(
                    "SELECT candidate_symbols, resolved_symbol_id FROM raw_references"):
                for candidate in json.loads(candidate_json):
                    self.assertIn(candidate, node_ids)
                if resolved_id is not None:
                    self.assertIn(resolved_id, node_ids)
        for table in ("files", "nodes", "edges", "raw_references"):
            with self.subTest(table=table):
                self.assertEqual(
                    _normalized_rows(db_incremental, table),
                    _normalized_rows(db_full, table),
                )


if __name__ == "__main__":
    unittest.main()
