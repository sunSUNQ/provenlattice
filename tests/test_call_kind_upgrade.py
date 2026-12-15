"""Issue #195 (A3): v4 -> v5 graph upgrade, stale read gate and incremental parity."""
from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from provenlattice import cli, java_semantic
from provenlattice.analysis_query import query_analysis
from provenlattice.defect_query import query_defect_candidates
from provenlattice.graph import (
    PARSER_FACTS_VERSION,
    StaleGraphError,
    full_index,
    graph_freshness,
)
from provenlattice.incremental import incremental_update
from provenlattice.overlay import GraphView
from provenlattice.query import GraphQuery
from provenlattice.resolver import CALL_KIND_VERSION
from provenlattice.storage import SQLiteStorage

JAVA = """\
package com.example;

public class Case {
    void run() {
        helper();
        foreignOnly();
    }

    void helper() {
    }
}
"""
PY = """\
def foreignOnly():
    return 1


def pythonCaller():
    return foreignOnly()
"""


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def fetch_value(database: Path, sql: str):
    with closing(sqlite3.connect(database)) as conn:
        return conn.execute(sql).fetchone()[0]


def normalized_graph(database: Path) -> dict:
    conn = sqlite3.connect(database)
    conn.row_factory = sqlite3.Row
    calls = sorted(
        (row["sq"], row["dq"], row["sl"], row["dl"])
        for row in conn.execute(
            """SELECT s.qualified_name AS sq, d.qualified_name AS dq,
                      s.language AS sl, d.language AS dl
               FROM edges e JOIN nodes s ON s.id=e.src_id JOIN nodes d ON d.id=e.dst_id
               WHERE e.type='CALLS'"""
        )
    )
    nodes = sorted(
        (row["qualified_name"], row["kind"], row["language"], row["start_line"])
        for row in conn.execute(
            "SELECT qualified_name, kind, language, start_line FROM nodes "
            "WHERE kind IN ('Function','Method','Class','Struct','Interface','Type','Namespace')"
        )
    )
    files = sorted(row["path"] for row in conn.execute("SELECT path FROM files"))
    edges = sorted(
        (row["type"], row["sq"], row["dq"], row["provenance"], round(row["confidence"], 4))
        for row in conn.execute(
            """SELECT e.type, e.provenance, e.confidence,
                      s.qualified_name AS sq, d.qualified_name AS dq
               FROM edges e JOIN nodes s ON s.id=e.src_id JOIN nodes d ON d.id=e.dst_id
               WHERE COALESCE(json_extract(e.metadata, '$.layer'), 'code') != 'knowledge'"""
        )
    )
    refs = []
    for row in conn.execute(
        """SELECT f.path, rr.raw_name, rr.reference_type, rr.target_module,
                  rr.start_line, rr.end_line, rr.status, rr.resolution_strategy,
                  rr.provenance, rr.confidence, rr.candidate_symbols,
                  rr.resolved_symbol_id, rr.metadata
           FROM raw_references rr JOIN files f ON f.file_id=rr.file_id"""
    ):
        candidates = sorted(json.loads(row["candidate_symbols"] or "[]"))
        metadata = json.loads(row["metadata"] or "{}")
        refs.append((
            row["path"], row["raw_name"], row["reference_type"], row["target_module"],
            row["start_line"], row["end_line"], row["status"],
            tuple(candidates), row["resolved_symbol_id"], row["resolution_strategy"],
            row["provenance"], round(float(row["confidence"]), 4),
            json.dumps(metadata, sort_keys=True),
        ))
    refs.sort()
    conn.close()
    return {"calls": calls, "nodes": nodes, "files": files, "edges": edges, "refs": refs}


class CallKindUpgradeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "repo"
        write(self.root / "java/com/example/Case.java", JAVA)
        write(self.root / "python/foreign.py", PY)
        self.database = Path(self.temp.name) / "graph.db"
        full_index(self.root, self.database)

    # -- helpers ---------------------------------------------------------

    def downgrade(self, database: Path, *, call_kind: int = 4,
                  parser_facts: int = PARSER_FACTS_VERSION) -> None:
        conn = sqlite3.connect(database)
        conn.row_factory = sqlite3.Row
        for row in conn.execute("SELECT id, metadata FROM nodes WHERE kind='File'").fetchall():
            metadata = json.loads(row["metadata"])
            parsed = metadata.setdefault("parsed", {})
            parsed["call_kind_version"] = call_kind
            parsed["parser_facts_version"] = parser_facts
            conn.execute("UPDATE nodes SET metadata=? WHERE id=?",
                         (json.dumps(metadata, sort_keys=True), row["id"]))
        # Simulate the pre-A1 v4 graph: a resolved cross-language CALLS edge
        # on the Java -> Python pair plus its matching raw reference.
        src = conn.execute(
            "SELECT id FROM nodes WHERE qualified_name='com.example.Case.run'"
        ).fetchone()["id"]
        dst = conn.execute(
            "SELECT id FROM nodes WHERE qualified_name='python.foreign.foreignOnly'"
        ).fetchone()["id"]
        raw = conn.execute(
            "SELECT id FROM raw_references WHERE reference_type='CALLS' "
            "AND raw_name='foreignOnly' AND owner_symbol_id=?", (src,)
        ).fetchone()
        if raw is not None:
            conn.execute(
                "UPDATE raw_references SET status='resolved', resolved_symbol_id=?, "
                "candidate_symbols=?, resolution_strategy='unique_symbol_resolution', "
                "provenance='unique_symbol_resolution', confidence=0.75, metadata=? "
                "WHERE id=?",
                (dst, json.dumps([dst]),
                 json.dumps({"call_kind": "direct", "call_kind_version": call_kind}),
                 raw["id"]),
            )
            conn.execute(
                "INSERT OR REPLACE INTO edges VALUES(?,?,?,?,?,?,?,?)",
                ("edge:legacy-cross", src, dst, "CALLS", "unique_symbol_resolution",
                 0.75, 1, json.dumps({"raw_reference_id": raw["id"],
                                      "resolution": "unique_symbol_resolution"})),
            )
        conn.commit()
        conn.close()

    def fresh_clone(self, name: str = "clean.db") -> Path:
        target = Path(self.temp.name) / name
        full_index(self.root, target)
        return target

    def assert_same_graph(self, left: Path, right: Path) -> None:
        self.assertEqual(normalized_graph(left), normalized_graph(right))

    def update(self) -> dict:
        return incremental_update(self.root, self.database)

    # -- stale read gate -------------------------------------------------

    def test_stale_graph_blocks_queries_and_prompts_upgrade(self) -> None:
        self.downgrade(self.database)
        freshness = graph_freshness(self.database)
        self.assertFalse(freshness["fresh"])
        self.assertTrue(freshness["upgrade_required"])
        self.assertEqual(freshness["observed_call_kind_versions"], [4])
        self.assertEqual(freshness["reason"], "call_kind_version_mismatch")
        with self.assertRaises(StaleGraphError) as raised:
            GraphQuery(self.database)
        self.assertIn("provenlattice update", str(raised.exception))
        self.assertIn("provenlattice index", str(raised.exception))
        with self.assertRaises(StaleGraphError):
            GraphView(self.database)
        with GraphQuery(self.database, allow_stale=True) as query:
            status = query.status()["data"]
            self.assertFalse(status["freshness"]["fresh"])
            self.assertTrue(status["freshness"]["upgrade_required"])

        status_args = cli.build_parser().parse_args(
            ["status", "--database", str(self.database)])
        status_result = cli.run(status_args)["data"]
        self.assertTrue(status_result["freshness"]["upgrade_required"])
        callers_args = cli.build_parser().parse_args(
            ["callers", "foreignOnly", "--database", str(self.database)])
        callers_result = cli.run(callers_args)
        self.assertEqual(callers_result["status"], "failed")
        self.assertEqual(callers_result["error"]["code"], "stale_graph")
        task_args = cli.build_parser().parse_args(
            ["task-context", "foreignOnly", "--database", str(self.database)])
        self.assertEqual(cli.run(task_args)["status"], "stale")

        analysis = query_analysis(
            self.root, "ast", file_path="python/foreign.py", database=self.database)
        self.assertEqual(analysis["status"], "stale")
        self.assertEqual(analysis["reason"], "graph_upgrade_required")
        defect = query_defect_candidates(self.root, database=self.database)
        self.assertEqual(defect["status"], "stale")
        self.assertEqual(defect["reason"], "graph_upgrade_required")

        merged = java_semantic.merge_with_l1(
            java_semantic.SemanticResult(
                status="available", bindings=[], meta={"classpath_fingerprint": "cp:x"}),
            self.database)
        self.assertEqual(merged["status"], "stale")
        self.assertEqual(merged["reason"], "l1_graph_stale")
        self.assertEqual(merged["sites"], [])
        self.assertTrue(merged["freshness"]["upgrade_required"])

    def test_parser_facts_version_mismatch_migrates(self) -> None:
        conn = sqlite3.connect(self.database)
        conn.row_factory = sqlite3.Row
        for row in conn.execute("SELECT id, metadata FROM nodes WHERE kind='File'").fetchall():
            metadata = json.loads(row["metadata"])
            metadata["parsed"]["parser_facts_version"] = PARSER_FACTS_VERSION - 1
            conn.execute("UPDATE nodes SET metadata=? WHERE id=?",
                         (json.dumps(metadata, sort_keys=True), row["id"]))
        conn.commit()
        conn.close()
        freshness = graph_freshness(self.database)
        self.assertFalse(freshness["fresh"])
        self.assertEqual(freshness["reason"], "parser_facts_version_mismatch")
        with self.assertRaises(StaleGraphError):
            GraphQuery(self.database)
        result = self.update()
        self.assertTrue(result["changed"])
        self.assertEqual(result["metrics"]["files_reparsed"], 2)
        self.assertTrue(graph_freshness(self.database)["fresh"])
        self.assert_same_graph(self.database, self.fresh_clone("clean-parser-facts.db"))

    def test_mixed_file_versions_fail_closed(self) -> None:
        conn = sqlite3.connect(self.database)
        row = conn.execute(
            "SELECT id, metadata FROM nodes WHERE kind='File' LIMIT 1").fetchone()
        metadata = json.loads(row[1])
        metadata["parsed"]["call_kind_version"] = 4
        conn.execute("UPDATE nodes SET metadata=? WHERE id=?",
                     (json.dumps(metadata), row[0]))
        conn.commit()
        conn.close()
        freshness = graph_freshness(self.database)
        self.assertFalse(freshness["fresh"])
        self.assertEqual(freshness["stale_files"], 1)
        with self.assertRaises(StaleGraphError):
            GraphQuery(self.database)

    # -- migration -------------------------------------------------------

    def test_no_source_change_update_migrates_v4_and_matches_full(self) -> None:
        self.downgrade(self.database)
        result = self.update()
        self.assertTrue(result["changed"])
        self.assertEqual(result["graph_generation"], 2)
        self.assertEqual(result["metrics"]["references_reused"], 0)
        self.assertGreater(result["metrics"]["references_reprocessed"], 0)
        self.assertEqual(graph_freshness(self.database)["fresh"], True)
        with GraphQuery(self.database) as query:
            self.assertEqual(
                [n["qualified_name"] for n in query.get_callers("python.foreign.foreignOnly")["data"]],
                ["python.foreign.pythonCaller"],
            )
            self.assertEqual(
                {n["qualified_name"] for n in query.get_callees("com.example.Case.run")["data"]},
                {"com.example.Case.helper"},
            )
        clean = self.fresh_clone("clean-migrated.db")
        self.assert_same_graph(self.database, clean)
        with closing(sqlite3.connect(self.database)) as conn:
            versions = [row[0] for row in conn.execute(
                "SELECT json_extract(metadata, '$.parsed.call_kind_version') "
                "FROM nodes WHERE kind='File'")]
        self.assertTrue(versions and all(v == CALL_KIND_VERSION for v in versions))
        # Idempotent: a second update is the no-change fast path.
        second = self.update()
        self.assertFalse(second["changed"])
        self.assertEqual(second["graph_generation"], 2)
        self.assert_same_graph(self.database, clean)

    def test_failed_migration_rolls_back_and_retry_succeeds(self) -> None:
        self.downgrade(self.database)
        before = normalized_graph(self.database)
        with mock.patch.object(
            SQLiteStorage, "replace_snapshot",
            side_effect=RuntimeError("injected migration failure"),
        ):
            with self.assertRaises(RuntimeError):
                self.update()
        self.assertEqual(
            fetch_value(self.database, "SELECT current_generation FROM repositories"), 1)
        self.assertEqual(graph_freshness(self.database)["fresh"], False)
        self.assertEqual(normalized_graph(self.database), before)
        result = self.update()
        self.assertTrue(result["changed"])
        self.assertEqual(result["graph_generation"], 2)
        self.assert_same_graph(self.database, self.fresh_clone("clean-retry.db"))

    def test_v4_migration_after_source_rename_and_delete_matches_full(self) -> None:
        self.downgrade(self.database)
        shutil.move(str(self.root / "python/foreign.py"),
                    str(self.root / "python/renamed.py"))
        write(self.root / "java/com/example/Extra.java",
              "package com.example;\npublic class Extra { void run() { foreignOnly(); } }\n")
        result = self.update()
        self.assertTrue(result["changed"])
        self.assertEqual(result["graph_generation"], 2)
        clean = self.fresh_clone("clean-v4-renamed.db")
        self.assert_same_graph(self.database, clean)
        # Old file path and its stale target nodes must be gone.
        self.assertNotIn("python/foreign.py", normalized_graph(self.database)["files"])
        self.assertIn("python/renamed.py", normalized_graph(self.database)["files"])
        with GraphQuery(self.database) as query:
            self.assertEqual(
                [n["qualified_name"] for n in
                 query.get_callers("python.renamed.foreignOnly")["data"]],
                ["python.renamed.pythonCaller"],
            )

    def test_stepwise_add_modify_rename_delete_restore_matches_full(self) -> None:
        self.downgrade(self.database)
        self.update()
        clean_counter = [0]

        def compare() -> None:
            clean_counter[0] += 1
            clean = self.fresh_clone(f"step-clean-{clean_counter[0]}.db")
            self.assert_same_graph(self.database, clean)

        compare()
        # Add a file.
        write(self.root / "python/added.py", "def added():\n    return 1\n")
        self.assertTrue(self.update()["changed"])
        compare()
        # Modify both sides so the Python call target changes.
        write(self.root / "python/foreign.py",
              PY + "\n\ndef addedCall():\n    return 2\n\n\ndef caller():\n    return addedCall()\n")
        write(self.root / "java/com/example/Case.java",
              JAVA.replace("void helper() {\n    }",
                           "void helper() {\n        addedCall();\n    }"))
        self.assertTrue(self.update()["changed"])
        compare()
        # Rename a file: old target must not linger.
        shutil.move(str(self.root / "python/foreign.py"),
                    str(self.root / "python/renamed.py"))
        self.assertTrue(self.update()["changed"])
        compare()
        # Delete the renamed file.
        (self.root / "python/renamed.py").unlink()
        self.assertTrue(self.update()["changed"])
        compare()
        # Restore it.
        write(self.root / "python/renamed.py", PY)
        self.assertTrue(self.update()["changed"])
        compare()
        # No change after restore: fast path, same generation.
        generation = fetch_value(self.database, "SELECT current_generation FROM repositories")
        result = self.update()
        self.assertFalse(result["changed"])
        self.assertEqual(result["graph_generation"], generation)
        compare()

    def test_missing_file_metadata_is_repaired_or_requests_index(self) -> None:
        conn = sqlite3.connect(self.database)
        conn.execute("DELETE FROM nodes WHERE kind='File'")
        conn.commit()
        conn.close()
        freshness = graph_freshness(self.database)
        self.assertFalse(freshness["fresh"])
        self.assertIn("file_metadata_version_missing", freshness["reasons"])
        with self.assertRaises(StaleGraphError):
            GraphQuery(self.database)
        # parser facts are re-parsed when the File metadata is missing.
        result = self.update()
        self.assertTrue(result["changed"])
        self.assertTrue(graph_freshness(self.database)["fresh"])
        self.assert_same_graph(self.database, self.fresh_clone("clean-missing-meta.db"))


if __name__ == "__main__":
    unittest.main()
