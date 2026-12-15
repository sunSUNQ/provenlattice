"""Issue #196 (B1): execution extension asset switches, isolation and freshness."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from provenlattice import cli, execution_assets
from provenlattice.execution_assets import (
    EXECUTION_INPUT_VERSION,
    execution_assets_status,
    query_execution_assets,
)
from provenlattice.graph import full_index
from provenlattice.incremental import incremental_update
from provenlattice.query import GraphQuery


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def make_provider(marker: str = "v1"):
    def provider(root, sources, parsed_files, generation):
        facts = []
        relations = []
        scripts = sorted(
            source.relative_path for source in sources
            if source.relative_path.startswith("scripts/")
        )
        for source in sources:
            if not source.relative_path.endswith(".py"):
                continue
            rel = source.relative_path
            text = source.path.read_text(encoding="utf-8")
            facts.append({
                "id": f"fact:{rel}:marker", "kind": "file_marker", "file": rel,
                "line": 1, "length": len(text), "marker": marker,
            })
            for callee in ("beta", "gamma"):
                if f"{callee}()" in text:
                    facts.append({
                        "id": f"fact:{rel}:call_{callee}", "kind": "call_site", "file": rel,
                        "line": 2, "callee": callee,
                    })
                    relations.append({
                        "id": f"rel:{rel}:call_{callee}", "kind": "calls_candidate",
                        "src": f"fact:{rel}:call_{callee}", "dst": f"symbol:{callee}",
                        "file": rel, "candidates": [callee],
                    })
            if "CMD =" in text:
                line = next(i for i, value in enumerate(text.splitlines(), 1)
                            if "CMD =" in value)
                facts.append({
                    "id": f"fact:{rel}:constant_CMD", "kind": "command_constant",
                    "file": rel, "line": line,
                    "value": "python scripts/run.py",
                })
        if scripts:
            facts.append({
                "id": "fact:scripts:candidates", "kind": "script_candidate_set",
                "candidates": scripts,
            })
            for rel in scripts:
                facts.append({
                    "id": f"fact:script:{rel}", "kind": "script_target",
                    "file": rel, "line": 1, "path": rel,
                })
        return facts, relations
    return provider


def base_snapshot(database: Path) -> dict:
    with closing(sqlite3.connect(database)) as conn:
        conn.row_factory = sqlite3.Row
        calls = sorted(
            (row["sq"], row["dq"], row["sl"], row["dl"])
            for row in conn.execute(
                """SELECT s.qualified_name sq, d.qualified_name dq,
                          s.language sl, d.language dl
                   FROM edges e JOIN nodes s ON s.id=e.src_id JOIN nodes d ON d.id=e.dst_id
                   WHERE e.type='CALLS'"""
            )
        )
        node_count = conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
        edge_count = conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
        meta = json.loads(
            conn.execute("SELECT metadata FROM repositories LIMIT 1").fetchone()[0] or "{}"
        )
    return {"calls": calls, "nodes": node_count, "edges": edge_count,
            "has_manifest": execution_assets.MANIFEST_KEY in meta,
            "metadata": meta}


def table_names(database: Path) -> set[str]:
    with closing(sqlite3.connect(database)) as conn:
        return {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}


class ExecutionAssetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "repo"
        write(self.root / "python/a.py", "def alpha():\n    return beta()\n")
        write(self.root / "python/b.py", "def beta():\n    return 1\n")
        write(self.root / "scripts/run.py", "print('run')\n")
        self.database = Path(self.temp.name) / "graph.db"

    def providers(self):
        return make_provider("v1")

    def clean_base(self, name: str) -> dict:
        clean = Path(self.temp.name) / name
        full_index(self.root, clean)
        return base_snapshot(clean)

    # -- default off / independent switches ------------------------------

    def test_default_off_produces_no_extension_assets_or_api_change(self) -> None:
        result = full_index(self.root, self.database)
        self.assertNotIn("execution", result)
        self.assertNotIn("analysis_nodes", table_names(self.database))
        self.assertNotIn("analysis_edges", table_names(self.database))
        snapshot = base_snapshot(self.database)
        self.assertFalse(snapshot["has_manifest"])
        self.assertEqual(snapshot["calls"], self.clean_base("clean-off.db")["calls"])
        disabled = query_execution_assets(self.database)
        self.assertEqual(disabled["status"], "disabled")
        self.assertEqual(disabled["facts"], [])
        enabled = query_execution_assets(self.database, enabled=True)
        self.assertEqual(enabled["status"], "not_built")
        self.assertEqual(enabled["reason"], "manifest_missing")
        # Query must not create extension tables or trigger a build.
        self.assertNotIn("analysis_nodes", table_names(self.database))
        self.assertFalse(base_snapshot(self.database)["has_manifest"])

    def test_build_empty_and_query_switch_are_independent(self) -> None:
        result = full_index(self.root, self.database, build_execution=True)
        self.assertEqual(result["execution"]["status"], "built_empty")
        # Default-off CLI build entry matches the API switch.
        cli_db = Path(self.temp.name) / "cli-exec.db"
        args = cli.build_parser().parse_args(
            ["index", str(self.root), "--database", str(cli_db), "--build-execution"])
        cli_result = cli.run(args)
        self.assertEqual(cli_result["execution"]["status"], "built_empty")
        self.assertEqual(query_execution_assets(cli_db, enabled=True)["status"],
                         "built_empty")
        self.assertEqual(result["execution"]["fact_count"], 0)
        disabled = query_execution_assets(self.database)
        self.assertEqual(disabled["status"], "disabled")
        self.assertEqual(disabled["facts"], [])
        enabled = query_execution_assets(self.database, enabled=True)
        self.assertEqual(enabled["status"], "built_empty")
        self.assertEqual(enabled["counts"], {"facts": 0, "relations": 0})
        status = execution_assets_status(self.database, enabled=True)
        self.assertEqual(status["status"], "built_empty")
        self.assertNotIn("facts", status)
        self.assertNotIn("relations", status)
        self.assertEqual(base_snapshot(self.database)["calls"],
                         self.clean_base("clean-empty.db")["calls"])

    def test_build_on_query_off_does_not_change_base_graph(self) -> None:
        result = full_index(
            self.root, self.database, build_execution=True,
            execution_provider=self.providers())
        self.assertEqual(result["execution"]["status"], "ready")
        self.assertGreater(result["execution"]["fact_count"], 0)
        self.assertGreaterEqual(result["execution"]["cost_ms"], 0)
        off_snapshot = self.clean_base("clean-base.db")
        on_snapshot = base_snapshot(self.database)
        self.assertEqual(on_snapshot["calls"], off_snapshot["calls"])
        self.assertEqual(on_snapshot["nodes"], off_snapshot["nodes"])
        self.assertEqual(on_snapshot["edges"], off_snapshot["edges"])
        self.assertTrue(on_snapshot["has_manifest"])
        disabled = query_execution_assets(self.database, enabled=False)
        self.assertEqual(disabled["status"], "disabled")
        ready = query_execution_assets(self.database, enabled=True)
        self.assertEqual(ready["status"], "ready")
        kinds = {fact["kind"] for fact in ready["facts"]}
        self.assertTrue({"call_site", "command_constant", "script_target"} <= kinds or
                        {"call_site", "script_target"} <= kinds)
        self.assertTrue(ready["relations"])
        self.assertTrue(all(rel["kind"] == "calls_candidate" for rel in ready["relations"]))
        with GraphQuery(self.database) as query:
            self.assertEqual(len(query.find_symbol("beta")["data"]), 1)
            counts = query.status()["data"]["counts"]
            self.assertEqual(counts["nodes"], off_snapshot["nodes"])
            self.assertEqual(counts["edges"], off_snapshot["edges"])

    # -- freshness / isolation / corruption ------------------------------

    def test_input_version_and_other_repo_are_rejected(self) -> None:
        full_index(self.root, self.database, build_execution=True,
                   execution_provider=self.providers(),
                   execution_input_version=EXECUTION_INPUT_VERSION + 1)
        stale = query_execution_assets(
            self.database, enabled=True,
            expected_input_version=EXECUTION_INPUT_VERSION)
        self.assertEqual(stale["status"], "stale")
        self.assertEqual(stale["reason"], "input_version_mismatch")
        self.assertEqual(stale["facts"], [])
        ready = query_execution_assets(
            self.database, enabled=True,
            expected_input_version=EXECUTION_INPUT_VERSION + 1)
        self.assertEqual(ready["status"], "ready")
        with closing(sqlite3.connect(self.database)) as conn:
            conn.execute("UPDATE repositories SET repo_id='repo:other'")
            conn.commit()
        mismatch = query_execution_assets(self.database, enabled=True)
        self.assertEqual(mismatch["status"], "unavailable")
        self.assertEqual(mismatch["reason"], "repository_mismatch")
        self.assertEqual(mismatch["facts"], [])

    def test_corrupt_partial_assets_fail_closed(self) -> None:
        full_index(self.root, self.database, build_execution=True,
                   execution_provider=self.providers())
        with closing(sqlite3.connect(self.database)) as conn:
            conn.execute(
                "DELETE FROM analysis_nodes WHERE feature=? AND analysis_node_id IN "
                "(SELECT analysis_node_id FROM analysis_nodes WHERE feature=? LIMIT 1)",
                (execution_assets.EXECUTION_FEATURE, execution_assets.EXECUTION_FEATURE),
            )
            conn.commit()
        result = query_execution_assets(self.database, enabled=True)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["reason"], "asset_integrity_mismatch")
        self.assertEqual(result["facts"], [])
        self.assertEqual(result["relations"], [])

    # -- failure isolation / retry ---------------------------------------

    def test_provider_failure_does_not_block_base_and_retry_succeeds(self) -> None:
        def failing(root, sources, parsed_files, generation):
            raise RuntimeError("provider boom")

        result = full_index(
            self.root, self.database, build_execution=True,
            execution_provider=failing)
        self.assertEqual(result["execution"]["status"], "failed")
        self.assertIn("provider boom", result["execution"]["reason"])
        base = base_snapshot(self.database)
        self.assertEqual(base["calls"], self.clean_base("clean-failed.db")["calls"])
        self.assertFalse(base["has_manifest"])
        self.assertEqual(query_execution_assets(self.database, enabled=True)["status"],
                         "not_built")
        # Retry on the unchanged base via the no-change update path.
        retry = incremental_update(
            self.root, self.database, build_execution=True,
            execution_provider=self.providers())
        self.assertFalse(retry["changed"])
        self.assertEqual(retry["execution"]["status"], "ready")
        self.assertFalse(retry["execution"]["reused"])
        self.assertEqual(query_execution_assets(self.database, enabled=True)["status"],
                         "ready")

    def test_failed_rebuild_keeps_old_generation_stale_until_retry(self) -> None:
        full_index(self.root, self.database, build_execution=True,
                   execution_provider=self.providers())

        def failing(root, sources, parsed_files, generation):
            raise RuntimeError("rebuild boom")

        write(self.root / "python/a.py",
              "def alpha():\n    return beta()\n\nCMD = 'python scripts/run.py'\n")
        update = incremental_update(
            self.root, self.database, build_execution=True,
            execution_provider=failing)
        self.assertTrue(update["changed"])
        self.assertEqual(update["execution"]["status"], "failed")
        stale = query_execution_assets(self.database, enabled=True)
        self.assertEqual(stale["status"], "stale")
        self.assertEqual(stale["reason"], "generation_mismatch")
        self.assertEqual(stale["facts"], [])
        retry = incremental_update(
            self.root, self.database, build_execution=True,
            execution_provider=self.providers())
        self.assertFalse(retry["changed"])
        self.assertEqual(retry["execution"]["status"], "ready")
        ready = query_execution_assets(self.database, enabled=True)
        self.assertEqual(ready["status"], "ready")
        self.assertIn("fact:python/a.py:constant_CMD",
                      {fact["id"] for fact in ready["facts"]})

    # -- incremental updates / switch-off then re-enable -----------------

    def test_incremental_updates_cover_facts_and_disabled_update_goes_stale(self) -> None:
        full_index(self.root, self.database, build_execution=True,
                   execution_provider=self.providers())
        before = query_execution_assets(self.database, enabled=True)
        self.assertEqual(before["status"], "ready")

        # Change call site + constant + script candidate set.
        write(self.root / "python/a.py",
              "def alpha():\n    return gamma()\n\nCMD = 'python scripts/run.py'\n")
        write(self.root / "scripts/extra.py", "print('extra')\n")
        update = incremental_update(
            self.root, self.database, build_execution=True,
            execution_provider=self.providers())
        self.assertTrue(update["changed"])
        self.assertEqual(update["execution"]["status"], "ready")
        self.assertEqual(update["execution"]["update_mode"], "full_rebuild")
        self.assertGreaterEqual(update["execution"]["cost_ms"], 0)
        after = query_execution_assets(self.database, enabled=True)
        facts = {fact["id"]: fact for fact in after["facts"]}
        self.assertIn("fact:python/a.py:call_gamma", facts)
        self.assertNotIn("fact:python/a.py:call_beta", facts)
        self.assertIn("fact:python/a.py:constant_CMD", facts)
        self.assertIn("fact:script:scripts/extra.py", facts)
        candidates = facts["fact:scripts:candidates"]["payload"]["candidates"]
        self.assertEqual(candidates, ["scripts/extra.py", "scripts/run.py"])
        self.assertEqual(after["freshness"]["base_generation"],
                         update["graph_generation"])
        self.assertEqual(base_snapshot(self.database)["calls"],
                         self.clean_base("clean-after-edit.db")["calls"])

        # Base update with build switch OFF invalidates the manifest but does
        # not publish or modify old extension facts.
        write(self.root / "python/a.py",
              "def alpha():\n    return beta()\n\nOTHER = 1\n")
        off = incremental_update(self.root, self.database, build_execution=False)
        self.assertTrue(off["changed"])
        self.assertNotIn("execution", off)
        stale = query_execution_assets(self.database, enabled=True)
        self.assertEqual(stale["status"], "stale")
        self.assertEqual(stale["reason"], "generation_mismatch")
        self.assertEqual(stale["facts"], [])

        # Re-enable build on no change: rebuilds for the current generation.
        reenable = incremental_update(
            self.root, self.database, build_execution=True,
            execution_provider=self.providers())
        self.assertFalse(reenable["changed"])
        self.assertFalse(reenable["execution"]["reused"])
        self.assertEqual(reenable["execution"]["status"], "ready")
        ready = query_execution_assets(self.database, enabled=True)
        self.assertEqual(ready["status"], "ready")
        self.assertIn("fact:python/a.py:marker", {f["id"] for f in ready["facts"]})
        self.assertNotIn("fact:python/a.py:constant_CMD",
                         {f["id"] for f in ready["facts"]})
        self.assertEqual(ready["freshness"]["base_generation"],
                         reenable["graph_generation"])

        # No-change update with build ON reuses fresh assets.
        reused = incremental_update(
            self.root, self.database, build_execution=True,
            execution_provider=self.providers())
        self.assertFalse(reused["changed"])
        self.assertTrue(reused["execution"]["reused"])
        self.assertEqual(reused["execution"]["cost_ms"], 0.0)

    def test_invalid_provider_output_fails_closed(self) -> None:
        def duplicate(root, sources, parsed_files, generation):
            return [{"id": "dup", "kind": "x"}, {"id": "dup", "kind": "y"}], []

        result = full_index(self.root, self.database, build_execution=True,
                            execution_provider=duplicate)
        self.assertEqual(result["execution"]["status"], "failed")
        self.assertIn("duplicate fact id", result["execution"]["reason"])
        self.assertEqual(query_execution_assets(self.database, enabled=True)["status"],
                         "not_built")
        self.assertEqual(base_snapshot(self.database)["calls"],
                         self.clean_base("clean-invalid.db")["calls"])


if __name__ == "__main__":
    unittest.main()
