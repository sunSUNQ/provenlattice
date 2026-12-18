"""Issue #199 (B4): unified execution-query contract across five interfaces.

Covers the canonical envelope, three-state target evidence, default-off/A3
compatibility, built-empty vs ready-zero vs not-built vs stale vs unavailable
vs failed states, candidate non-promotion, pagination provenance and the
A2-style base CALLS/non-mutation checks.  Inputs are parsed as data only.
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from provenlattice import cli
from provenlattice.evidence_projection import ir, ir_v2, skill_api
from provenlattice.execution_assets import MANIFEST_KEY
from provenlattice.execution_query import query_execution
from provenlattice.fact_slice import (
    FactSliceBudget, FactSliceRequest, build_fact_slice, slice_to_ir_v1,
    slice_to_ir_v2,
)
from provenlattice.graph import full_index
from provenlattice.incremental import incremental_update
from provenlattice.query import GraphQuery

C_FILE = "src/exec_cases.c"
JAVA_FILE = "java/ExecCases.java"
C_SOURCE = '''#include <stdio.h>
#include <stdlib.h>

static const char *CMD = "python scripts/run.py";

void resolved_cases(void) {
    system("python scripts/run.py");
    system(CMD);
}

void candidate_case(void) {
    system("python tool.py");
}

void unknown_cwd_case(void) {
    system("python unique.py");
}

void dynamic_case(const char *script) {
    system(script);
}

void external_config_case(void) {
    const char *command = getenv("SCRIPT_CMD");
    system(command);
}

void unused_case(void) {
    const char *not_executed = "python scripts/never.py";
    printf("%s\\n", not_executed);
}
'''
JAVA_SOURCE = '''public class ExecCases {
    private static final String PY_CMD = "python scripts/java_run.py";

    void resolvedDirect() throws Exception {
        new ProcessBuilder("python", "scripts/java_run.py").start();
    }

    void resolvedConst() throws Exception {
        Runtime.getRuntime().exec(PY_CMD);
    }

    void candidate() throws Exception {
        new ProcessBuilder("python", "tool.py").start();
    }

    void dynamic(String target) throws Exception {
        new ProcessBuilder("python", target).start();
    }

    void unused() {
        String notRun = "python scripts/never_run.py";
        System.out.println(notRun);
    }
}
'''
SCRIPTS = (
    "scripts/run.py", "scripts/java_run.py", "scripts/unique.py",
    "scripts/tool.py", "scripts/a/tool.py", "scripts/b/tool.py",
)


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def build_fixture(root: Path) -> None:
    write(root / C_FILE, C_SOURCE)
    write(root / JAVA_FILE, JAVA_SOURCE)
    for script in SCRIPTS:
        write(root / script, "# fixture script\n")


def line_of(root: Path, relative: str, needle: str) -> int:
    text = (root / relative).read_text(encoding="utf-8")
    return next(
        index for index, line in enumerate(text.splitlines(), 1)
        if needle in line)


def base_calls(database: Path) -> list[tuple]:
    with closing(sqlite3.connect(database)) as conn:
        return sorted(
            (row[0], row[1], row[2])
            for row in conn.execute(
                """SELECT s.qualified_name, d.qualified_name, e.type
                   FROM edges e JOIN nodes s ON s.id=e.src_id
                   JOIN nodes d ON d.id=e.dst_id WHERE e.type='CALLS'"""))


class ExecutionQueryContractTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.root = self.tmp / "repo"
        build_fixture(self.root)
        self.db = self.tmp / "graph.db"
        full_index(self.root, self.db, build_execution=True)

    def cli_execution(self, database: Path, *extra: str, include: bool = True) -> dict:
        argv = ["execution", str(self.root), "--database", str(database)]
        if include:
            argv.append("--include-execution")
        argv.extend(extra)
        return cli.run(cli.build_parser().parse_args(argv))

    def test_canonical_envelope_three_states_and_evidence(self) -> None:
        result = query_execution(self.db, enabled=True, file=C_FILE)
        self.assertEqual(result["version"], "execution-query-v1")
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["counts"]["total"], 10)
        self.assertEqual(result["counts"]["matched"], 6)
        self.assertEqual(result["counts"]["resolved"], 2)
        self.assertEqual(result["counts"]["candidate"], 2)
        self.assertEqual(result["counts"]["unresolved"], 2)
        self.assertEqual(result["asset"]["input_version"], 3)
        self.assertEqual(result["asset"]["base_generation"], 1)
        self.assertRegex(result["asset"]["asset_digest"], r"^[0-9a-f]{64}$")
        self.assertEqual(result["relations"], [])

        entries = result["entries"]
        self.assertEqual(
            [entry["file"] for entry in entries], [C_FILE] * 6)
        self.assertEqual([entry["line"] for entry in entries],
                         sorted(entry["line"] for entry in entries))
        for entry in entries:
            self.assertEqual(entry["kind"], "call_site")
            self.assertEqual(entry["column"] >= 1, True)
            evidence = entry["evidence"]
            self.assertEqual(evidence["call_site"]["file"], C_FILE)
            self.assertEqual(evidence["call_site"]["line"], entry["line"])
            self.assertEqual(evidence["call_site"]["fact_id"], entry["fact_id"])
            self.assertEqual(evidence["target_resolution"]["status"], entry["status"])
            self.assertEqual(evidence["asset"]["asset_digest"],
                             result["asset"]["asset_digest"])
            self.assertTrue(entry["arguments"])
            for index, argument in enumerate(entry["arguments"]):
                self.assertEqual(argument["index"], index)
                self.assertIn("sources", argument)

        resolved = [entry for entry in entries if entry["status"] == "resolved"]
        for entry in resolved:
            self.assertIsNone(entry["reason"])
            self.assertEqual(entry["target"]["path"], "scripts/run.py")
            self.assertEqual(entry["target"]["language"], "python")
            self.assertEqual(entry["target"]["match"], "repo_relative")
            self.assertEqual(entry["targets"], [entry["target"]])
            self.assertTrue(entry["evidence"]["target_resolution"]["cwd_verified"])
            self.assertEqual(entry["evidence"]["target_resolution"]["path_basis"],
                             "repo_relative")
            self.assertEqual(entry["command"], "python scripts/run.py")

        direct_line = line_of(self.root, C_FILE,
                              'system("python scripts/run.py")')
        const_line = line_of(self.root, C_FILE, "system(CMD)")
        self.assertEqual([entry["line"] for entry in resolved],
                         [direct_line, const_line])
        direct = resolved[0]
        self.assertEqual(direct["arguments"][0]["value"],
                         "python scripts/run.py")
        self.assertEqual(
            direct["definition_sources"][0]["kind"], "literal")
        const_entry = resolved[1]
        self.assertEqual(const_entry["arguments"][0]["value"],
                         "python scripts/run.py")
        self.assertTrue(any(
            source["name"] == "CMD" and source["line"] == 4
            for source in const_entry["definition_sources"]))

        candidate = [entry for entry in entries if entry["status"] == "candidate"]
        reasons = {entry["reason"]: entry for entry in candidate}
        self.assertEqual(set(reasons), {"ambiguous_cwd", "unknown_cwd"})
        ambiguous = reasons["ambiguous_cwd"]
        self.assertIsNone(ambiguous["target"])
        self.assertFalse(ambiguous["evidence"]["target_resolution"]["cwd_verified"])
        self.assertEqual(
            sorted(target["path"] for target in ambiguous["targets"]),
            ["scripts/a/tool.py", "scripts/b/tool.py", "scripts/tool.py"])
        unknown = reasons["unknown_cwd"]
        self.assertIsNone(unknown["target"])
        self.assertEqual([target["path"] for target in unknown["targets"]],
                         ["scripts/unique.py"])
        self.assertFalse(unknown["evidence"]["target_resolution"]["cwd_verified"])

        unresolved = [entry for entry in entries if entry["status"] == "unresolved"]
        by_reason = {entry["reason"]: entry for entry in unresolved}
        self.assertEqual(set(by_reason), {"dynamic", "external_config"})
        dynamic = by_reason["dynamic"]
        self.assertEqual(dynamic["line"],
                         line_of(self.root, C_FILE, "system(script)"))
        self.assertIsNone(dynamic["arguments"][0]["value"])
        self.assertEqual(dynamic["arguments"][0]["reason"], "runtime_parameter")
        self.assertEqual([source["name"] for source in dynamic["definition_sources"]],
                         ["script"])
        self.assertIsNone(dynamic["target"])
        self.assertEqual(dynamic["targets"], [])
        external = by_reason["external_config"]
        self.assertEqual(
            external["line"],
            line_of(self.root, C_FILE, "system(command)"))
        self.assertEqual(external["arguments"][0]["reason"], "external_config")

        commands = {entry["command"] for entry in entries}
        self.assertNotIn("python scripts/never.py", commands)
        self.assertNotIn("python scripts/java_run.py", commands)

        java = query_execution(self.db, enabled=True, file=JAVA_FILE)
        self.assertEqual(java["status"], "ready")
        self.assertEqual(java["counts"]["total"], 10)
        self.assertEqual(java["counts"]["matched"], 4)
        self.assertEqual(java["counts"]["resolved"], 2)
        self.assertEqual(java["counts"]["candidate"], 1)
        self.assertEqual(java["counts"]["unresolved"], 1)
        self.assertTrue(all(entry["file"] == JAVA_FILE for entry in java["entries"]))
        java_resolved = [entry for entry in java["entries"]
                         if entry["status"] == "resolved"]
        self.assertTrue(all(entry["target"]["path"] == "scripts/java_run.py"
                            for entry in java_resolved))
        self.assertTrue(any(
            source["name"] == "PY_CMD"
            for entry in java_resolved for source in entry["definition_sources"]))

    def test_five_interfaces_agree_on_contract_snapshot(self) -> None:
        core = query_execution(self.db, enabled=True, file=C_FILE)

        with GraphQuery(self.db) as query:
            from_query = query.get_execution(
                include_execution=True, file=C_FILE)
        self.assertEqual(from_query, core)

        from_cli = self.cli_execution(self.db, "--file", C_FILE)
        self.assertEqual(from_cli, core)

        slice_value = build_fact_slice(
            self.root, self.db,
            request=FactSliceRequest(
                "explain", {"kind": "file", "path": C_FILE}, kinds=("graph",),
                include_execution=True))
        self.assertEqual(slice_value["execution"], core)
        execution_facts = [
            fact for fact in slice_value["facts"]
            if fact.get("fact_type") == "execution_call_site"]
        self.assertEqual(len(execution_facts), len(core["entries"]))
        by_fact_id = {entry["fact_id"]: entry for entry in core["entries"]}
        for fact in execution_facts:
            entry = by_fact_id[fact["fact_id"]]
            self.assertEqual(fact["source"], "execution")
            self.assertEqual(fact["file"], entry["file"])
            self.assertEqual(fact["line"], entry["line"])
            self.assertEqual(fact["resolution_status"], entry["status"])
            self.assertEqual(fact["provenance"]["fact_id"], entry["fact_id"])
            self.assertEqual(fact["provenance"]["status"], entry["status"])
            self.assertEqual(
                fact["provenance"]["asset_digest"],
                core["asset"]["asset_digest"])
            self.assertEqual(fact["provenance"]["arguments"], entry["arguments"])
            self.assertEqual(fact["provenance"]["definition_sources"],
                             entry["definition_sources"])

        ir_v1_doc = slice_to_ir_v1(slice_value)
        self.assertEqual(ir.validate_evidence_ir_v1(ir_v1_doc), [])
        self.assertEqual(ir_v1_doc["execution"], core)
        self.assertEqual(ir_v1_doc["bundle_status"], "ok")
        self.assertEqual(ir_v1_doc["facts"], [])
        self.assertEqual(ir_v1_doc["relations"], [])
        self.assertEqual(ir_v1_doc["locations"], [])

        ir_v2_doc = slice_to_ir_v2(slice_value)
        self.assertEqual(ir_v2.validate_evidence_ir_v2(ir_v2_doc), [])
        self.assertEqual(ir_v2_doc["execution"], core)
        self.assertEqual(ir_v2_doc["bundle_status"], "ok")
        self.assertEqual(ir_v2_doc["facts"], [])
        self.assertEqual(ir_v2_doc["relations"], [])

        from_skill = skill_api.resolve_execution_query(
            self.root, self.db, include_execution=True, file=C_FILE)
        self.assertEqual(from_skill, core)
        skill_slice = skill_api.resolve_fact_slice(
            self.root, self.db,
            selector={"kind": "file", "path": C_FILE,
                      "include_execution": True}, kinds=("graph",))
        self.assertEqual(skill_slice["slice"]["execution"], core)
        self.assertNotIn(skill_slice["slice_token"],
                         skill_slice["slice"]["slice_id"])
        skill_ir_v1 = skill_api.resolve_fact_slice(
            self.root, self.db,
            selector={"kind": "file", "path": C_FILE,
                      "include_execution": True}, kinds=("graph",),
            ir_version="1")
        self.assertEqual(skill_ir_v1["ir"]["execution"], core)
        skill_ir_v2 = skill_api.resolve_fact_slice(
            self.root, self.db,
            selector={"kind": "file", "path": C_FILE,
                      "include_execution": True}, kinds=("graph",),
            ir_version="2")
        self.assertEqual(skill_ir_v2["ir"]["execution"], core)
        capabilities = skill_api.list_skill_capabilities()
        execution_cap = capabilities["fact_slice"]["execution_query"]
        self.assertEqual(execution_cap["version"], "execution-query-v1")
        self.assertFalse(execution_cap["default"])
        self.assertEqual(execution_cap["target_statuses"],
                         ["resolved", "candidate", "unresolved"])

    def test_ready_zero_matches_built_empty_and_not_built_are_distinct(self) -> None:
        no_match = query_execution(self.db, enabled=True, file="no/such.file")
        self.assertEqual(no_match["status"], "ready")
        self.assertEqual(no_match["counts"]["matched"], 0)
        self.assertGreater(no_match["counts"]["total"], 0)
        self.assertEqual(no_match["entries"], [])
        self.assertIn("no_matching_execution_sites", no_match["limitations"])
        self.assertNotEqual(no_match["status"], "built_empty")

        filtered = query_execution(
            self.db, enabled=True, file=C_FILE, status="candidate")
        self.assertEqual(filtered["status"], "ready")
        self.assertEqual(filtered["counts"]["matched"], 2)
        self.assertEqual(filtered["counts"]["total"], 10)
        self.assertEqual(
            {entry["status"] for entry in filtered["entries"]}, {"candidate"})

        empty_root = self.tmp / "empty_repo"
        write(empty_root / "plain.py", "def plain():\n    return 1\n")
        empty_db = self.tmp / "empty.db"
        full_index(empty_root, empty_db, build_execution=True)
        built_empty = query_execution(empty_db, enabled=True)
        self.assertEqual(built_empty["status"], "built_empty")
        self.assertEqual(built_empty["counts"]["total"], 0)
        self.assertEqual(built_empty["entries"], [])
        self.assertIn("execution_built_empty", built_empty["limitations"])
        with GraphQuery(empty_db) as query:
            self.assertEqual(query.get_execution(include_execution=True)["status"],
                             "built_empty")

        not_built_db = self.tmp / "not_built.db"
        full_index(self.root, not_built_db)
        not_built = query_execution(not_built_db, enabled=True)
        self.assertEqual(not_built["status"], "not_built")
        self.assertEqual(not_built["reason"], "manifest_missing")
        self.assertEqual(not_built["entries"], [])
        self.assertEqual(not_built["freshness"]["current_generation"], 1)
        self.assertIsNone(not_built["freshness"]["base_generation"])
        self.assertEqual(self.cli_execution(not_built_db)["status"], "not_built")
        self.assertEqual(
            skill_api.resolve_execution_query(
                self.root, not_built_db, include_execution=True)["status"],
            "not_built")
        slice_not_built = build_fact_slice(
            self.root, not_built_db,
            request=FactSliceRequest(
                "explain", {"kind": "file", "path": C_FILE},
                include_execution=True))
        self.assertEqual(slice_not_built["execution"]["status"], "not_built")
        self.assertIn("execution_not_built", slice_not_built["limitations"])

    def test_stale_unavailable_failed_and_disabled_states(self) -> None:
        stale_root = self.tmp / "stale_repo"
        build_fixture(stale_root)
        stale_db = self.tmp / "stale.db"
        full_index(stale_root, stale_db, build_execution=True)
        write(stale_root / C_FILE, C_SOURCE + "\nvoid extra(void) {}\n")
        incremental_update(stale_root, stale_db, build_execution=False)
        stale = query_execution(stale_db, enabled=True, file=C_FILE)
        self.assertEqual(stale["status"], "stale")
        self.assertEqual(stale["reason"], "generation_mismatch")
        self.assertEqual(stale["entries"], [])
        self.assertEqual(stale["freshness"]["base_generation"], 1)
        self.assertEqual(stale["freshness"]["current_generation"], 2)
        self.assertEqual(self.cli_execution(stale_db)["status"], "stale")
        stale_slice = build_fact_slice(
            stale_root, stale_db,
            request=FactSliceRequest(
                "explain", {"kind": "file", "path": C_FILE},
                include_execution=True))
        self.assertEqual(stale_slice["execution"]["status"], "stale")
        self.assertEqual(
            slice_to_ir_v1(stale_slice)["bundle_status"], "stale")
        self.assertEqual(
            skill_api.resolve_execution_query(
                stale_root, stale_db, include_execution=True)["status"], "stale")

        corrupt_db = self.tmp / "corrupt.db"
        shutil.copy2(self.db, corrupt_db)
        with closing(sqlite3.connect(corrupt_db)) as conn:
            conn.execute(
                "UPDATE analysis_nodes SET payload='[]' WHERE feature='execution' AND "
                "analysis_node_id=(SELECT analysis_node_id FROM analysis_nodes "
                "WHERE feature='execution' ORDER BY analysis_node_id LIMIT 1)")
            conn.commit()
        unavailable = query_execution(corrupt_db, enabled=True, file=C_FILE)
        self.assertEqual(unavailable["status"], "unavailable")
        self.assertEqual(unavailable["reason"], "asset_payload_corrupt")
        self.assertEqual(unavailable["entries"], [])
        self.assertEqual(unavailable["counts"]["matched"], 0)
        self.assertEqual(self.cli_execution(corrupt_db)["status"], "unavailable")
        corrupt_slice = build_fact_slice(
            self.root, corrupt_db,
            request=FactSliceRequest(
                "explain", {"kind": "file", "path": C_FILE},
                include_execution=True))
        self.assertEqual(corrupt_slice["execution"]["status"], "unavailable")
        corrupt_ir = slice_to_ir_v1(corrupt_slice)
        self.assertEqual(corrupt_ir["bundle_status"], "failed")
        self.assertEqual(corrupt_ir["execution"]["status"], "unavailable")

        bad_filter = query_execution(self.db, enabled=True, status="nonsense")
        self.assertEqual(bad_filter["status"], "failed")
        self.assertEqual(bad_filter["reason"], "invalid_status")
        self.assertEqual(bad_filter["entries"], [])
        with mock.patch("provenlattice.execution_query.query_execution_assets",
                        side_effect=RuntimeError("boom")):
            failed = query_execution(self.db, enabled=True)
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["reason"], "execution_query_failed")
        self.assertEqual(failed["entries"], [])
        self.assertIn("RuntimeError", failed["limitations"])

        disabled = query_execution(self.tmp / "missing.db", enabled=False)
        self.assertEqual(disabled["status"], "disabled")
        self.assertEqual(disabled["reason"], "query_switch_disabled")
        self.assertFalse(disabled["enabled"])
        self.assertEqual(disabled["entries"], [])
        self.assertEqual(self.cli_execution(self.db, include=False)["status"],
                         "disabled")
        with GraphQuery(self.db) as query:
            self.assertEqual(
                query.get_execution(include_execution=False)["status"], "disabled")
        self.assertEqual(
            skill_api.resolve_execution_query(
                self.root, self.db, include_execution=False)["status"], "disabled")

    def test_default_a3_responses_stay_unchanged_and_disabled_never_reads(self) -> None:
        with mock.patch("provenlattice.execution_query.query_execution_assets",
                        side_effect=AssertionError("must not read assets")):
            self.assertEqual(query_execution(self.db)["status"], "disabled")
            default_slice = build_fact_slice(
                self.root, self.db,
                request=FactSliceRequest(
                    "explain", {"kind": "file", "path": C_FILE}))
            self.assertNotIn("execution", default_slice)
            self.assertNotIn("execution_call_site", json.dumps(default_slice))
            default_skill = skill_api.resolve_fact_slice(
                self.root, self.db,
                selector={"kind": "file", "path": C_FILE})
            self.assertNotIn("execution", default_skill["slice"])
            self.assertEqual(
                skill_api.resolve_execution_query(
                    self.root, self.db)["status"], "disabled")
            self.assertEqual(
                cli.run(cli.build_parser().parse_args(
                    ["execution", str(self.root), "--database", str(self.db)]))["status"],
                "disabled")
            with GraphQuery(self.db) as query:
                self.assertEqual(
                    query.get_execution()["status"], "disabled")

        plain_status = cli.run(cli.build_parser().parse_args(
            ["status", "--database", str(self.db)]))
        self.assertNotIn("execution", plain_status)
        self.assertIn("freshness", plain_status["data"])
        explained = cli.run(cli.build_parser().parse_args(
            ["status", "--database", str(self.db), "--include-execution"]))
        self.assertIn("execution", explained)
        self.assertEqual(explained["execution"]["status"], "ready")
        self.assertEqual(explained["data"]["counts"], plain_status["data"]["counts"])

        default_request = FactSliceRequest("explain", {"kind": "file", "path": C_FILE})
        self.assertFalse(default_request.include_execution)
        signature = skill_api.resolve_fact_slice(
            self.root, self.db, selector={"kind": "file", "path": C_FILE},
            kinds=("graph",))
        self.assertNotIn("execution", signature["slice"])
        with self.assertRaisesRegex(Exception, "ir_not_supported"):
            slice_to_ir_v1(signature["slice"])

    def test_candidate_not_promoted_and_a2_leak_check(self) -> None:
        off_db = self.tmp / "off.db"
        full_index(self.root, off_db)
        self.assertEqual(base_calls(self.db), base_calls(off_db))
        before = self.db.read_bytes()
        result = query_execution(self.db, enabled=True)
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["relations"], [])
        for entry in result["entries"]:
            if entry["status"] == "candidate":
                self.assertIsNone(entry["target"])
                self.assertTrue(entry["targets"])
                self.assertNotIn("resolved", json.dumps(entry["target"]))
        with GraphQuery(self.db) as query:
            callers = query.get_callers("system")
            self.assertNotIn("execution_call_site", json.dumps(callers))
        self.assertEqual(base_calls(self.db), base_calls(off_db))

        slice_value = build_fact_slice(
            self.root, self.db,
            request=FactSliceRequest(
                "explain", {"kind": "file", "path": C_FILE},
                include_execution=True))
        self.assertFalse(any(
            relation.get("relation_type") == "CALLS"
            for relation in slice_value["relations"]))
        candidates = [
            fact for fact in slice_value["facts"]
            if fact.get("fact_type") == "execution_call_site"
            and fact.get("resolution_status") == "candidate"]
        self.assertEqual(len(candidates), 2)
        for fact in candidates:
            self.assertIsNone(fact["confidence"])
            self.assertEqual(
                fact["provenance"]["target"], None)
            self.assertTrue(fact["provenance"]["targets"])
            self.assertIn("target_candidate", fact["limitations"])
        ir_doc = slice_to_ir_v1(slice_value)
        self.assertEqual(ir_doc["relations"], [])
        self.assertEqual(ir_doc["facts"], [])
        self.assertTrue(all(entry["status"] in ("resolved", "candidate", "unresolved")
                            for entry in ir_doc["execution"]["entries"]))

    def test_pagination_preserves_provenance_and_counts(self) -> None:
        full = query_execution(self.db, enabled=True, file=C_FILE)
        first = query_execution(
            self.db, enabled=True, file=C_FILE, limit=1)
        second = query_execution(
            self.db, enabled=True, file=C_FILE, limit=1, offset=1)
        self.assertEqual(first["counts"]["total"], 10)
        self.assertEqual(first["counts"]["matched"], 6)
        self.assertEqual(first["counts"]["returned"], 1)
        self.assertTrue(first["pagination"]["truncated"])
        self.assertIn("result_truncated", first["limitations"])
        self.assertEqual(first["entries"], full["entries"][:1])
        self.assertEqual(second["entries"], full["entries"][1:2])
        entry = first["entries"][0]
        self.assertEqual(entry["evidence"], full["entries"][0]["evidence"])
        self.assertEqual(entry["arguments"], full["entries"][0]["arguments"])
        self.assertEqual(entry["definition_sources"],
                         full["entries"][0]["definition_sources"])
        beyond = query_execution(
            self.db, enabled=True, file=C_FILE, limit=1, offset=99)
        self.assertEqual(beyond["entries"], [])
        self.assertFalse(beyond["pagination"]["truncated"])
        self.assertEqual(beyond["counts"]["matched"], 6)
        self.assertEqual(beyond["counts"]["returned"], 0)
        invalid = query_execution(
            self.db, enabled=True, limit=0)
        self.assertEqual(invalid["status"], "failed")
        self.assertEqual(invalid["reason"], "invalid_limit")

    def test_input_version_mismatch_is_stale_and_no_facts(self) -> None:
        version_db = self.tmp / "version.db"
        shutil.copy2(self.db, version_db)
        with closing(sqlite3.connect(version_db)) as conn:
            row = conn.execute(
                "SELECT repo_id, metadata FROM repositories LIMIT 1").fetchone()
            metadata = json.loads(row[1] or "{}")
            metadata[MANIFEST_KEY]["input_version"] = 2
            conn.execute(
                "UPDATE repositories SET metadata=? WHERE repo_id=?",
                (json.dumps(metadata, sort_keys=True), row[0]))
            conn.commit()
        result = query_execution(version_db, enabled=True, file=C_FILE)
        self.assertEqual(result["status"], "stale")
        self.assertEqual(result["reason"], "input_version_mismatch")
        self.assertEqual(result["entries"], [])
        self.assertEqual(result["counts"]["matched"], 0)
        self.assertEqual(result["freshness"]["expected_input_version"], 3)
        self.assertEqual(result["freshness"]["input_version"], 2)
        self.assertEqual(self.cli_execution(version_db)["status"], "stale")

    def test_fact_slice_budget_trim_keeps_execution_provenance(self) -> None:
        slice_value = build_fact_slice(
            self.root, self.db,
            request=FactSliceRequest(
                "explain", {"kind": "file", "path": C_FILE}, kinds=("graph",),
                budget=FactSliceBudget(
                    max_facts=2, max_relations=1, max_locations=2,
                    max_payload_bytes=16384),
                include_execution=True))
        self.assertTrue(slice_value["truncation"]["truncated"])
        self.assertIn("budget_exhausted", slice_value["limitations"])
        self.assertEqual(len(slice_value["execution"]["entries"]), 6)
        self.assertEqual(slice_value["execution"]["counts"]["matched"], 6)
        retained = [fact for fact in slice_value["facts"]
                    if fact.get("fact_type") == "execution_call_site"]
        self.assertTrue(retained)
        for fact in retained:
            provenance = fact["provenance"]
            self.assertEqual(provenance["fact_id"], fact["fact_id"])
            self.assertEqual(provenance["asset_digest"],
                             slice_value["execution"]["asset"]["asset_digest"])
            self.assertEqual(provenance["arguments"],
                             next(entry["arguments"]
                                  for entry in slice_value["execution"]["entries"]
                                  if entry["fact_id"] == fact["fact_id"]))
            self.assertIn(provenance["status"], ("resolved", "candidate", "unresolved"))

    def test_response_size_and_stable_latency_measurement(self) -> None:
        payloads = []
        import time
        durations = []
        for _ in range(5):
            started = time.perf_counter()
            result = query_execution(self.db, enabled=True, file=C_FILE)
            durations.append((time.perf_counter() - started) * 1000)
            payloads.append(json.dumps(result, sort_keys=True))
        self.assertEqual(len(set(payloads)), 1)
        self.assertLess(len(payloads[0].encode("utf-8")), 200_000)
        self.assertTrue(all(duration >= 0 for duration in durations))

    def test_target_evidence_with_partial_arguments(self) -> None:
        path = "src/Plan.java"
        write(self.root / path, '''class Plan {
    void run(String v) throws Exception {
        new ProcessBuilder("python", "scripts/run.py").start();
        new ProcessBuilder("sh", "task.sh", v).start();
        new ProcessBuilder(v, "scripts/run.py").start();
        new ProcessBuilder("sh", "steps/task.sh", v).start();
        new ProcessBuilder("sh", "gone/task.sh", v).start();
        new ProcessBuilder("python", "scripts/run.py", v).start();
        new ProcessBuilder("sh", "steps/task.sh" + v).start();
    }
}''')
        for rel in ("src/steps/task.sh", "other/task.sh"):
            write(self.root / rel, "# fixture\n")
        incremental_update(self.root, self.db, build_execution=True)
        result = query_execution(self.db, enabled=True, file=path)
        self.assertEqual(result["relations"], [])
        expected = [
            ("resolved", None, ["scripts/run.py"], "repo_relative"),
            ("candidate", "ambiguous_cwd", ["other/task.sh", "src/steps/task.sh"], None),
            ("unresolved", "dynamic", [], None),
            ("resolved", None, ["src/steps/task.sh"], "source_relative"),
            ("unresolved", "not_in_repo", [], None),
            ("resolved", None, ["scripts/run.py"], "repo_relative"),
            ("unresolved", "dynamic", [], None),
        ]
        self.assertEqual(len(result["entries"]), len(expected))
        for line, (entry, case) in enumerate(zip(result["entries"], expected), 3):
            status, reason, paths, basis = case
            with self.subTest(line=line):
                self.assertEqual((entry["file"], entry["line"]), (path, line))
                self.assertEqual((entry["status"], entry["reason"]), (status, reason))
                self.assertEqual([t["path"] for t in entry["targets"]], paths)
                self.assertEqual((entry["target"] or {}).get("path"),
                                 paths[0] if status == "resolved" else None)
                evidence = entry["evidence"]["target_resolution"]
                self.assertEqual(evidence["path_basis"], basis)
                self.assertEqual(evidence["cwd_verified"], bool(basis) or reason == "not_in_repo")
                sources = entry["definition_sources"]
                self.assertTrue(any(s["line"] == line and s["kind"] == "literal" for s in sources))
                if line > 3:
                    self.assertIsNone(entry["command"])
                    self.assertTrue(any(s["line"] == 2 and s["name"] == "v" for s in sources))
        with GraphQuery(self.db) as query:
            self.assertEqual(query.get_execution(include_execution=True, file=path), result)
        self.assertEqual(self.cli_execution(self.db, "--file", path), result)
        bundle = build_fact_slice(self.root, self.db, request=FactSliceRequest(
            "explain", {"kind": "file", "path": path}, include_execution=True))
        for projection in (bundle, slice_to_ir_v1(bundle), slice_to_ir_v2(bundle)):
            self.assertEqual(projection["execution"], result)
        self.assertEqual(skill_api.resolve_execution_query(
            self.root, self.db, include_execution=True, file=path), result)

    def test_shell_inventory_change_seen_by_five_interfaces(self) -> None:
        root = self.tmp / "shell_change_repo"
        write(root / "src/exec_shell.c",
              '#include <stdlib.h>\nvoid run(void){ system("sh scripts/run.sh"); }\n')
        write(root / "scripts/run.sh", "echo hi\n")
        db = self.tmp / "shell_change.db"
        full_index(root, db, build_execution=True)
        (root / "scripts/run.sh").unlink()
        update = incremental_update(root, db, build_execution=True)
        self.assertFalse(update["changed"])
        self.assertFalse(update["execution"]["reused"])
        self.assertEqual(update["execution"]["reason"], "script_inventory_changed")
        core = query_execution(db, enabled=True, file="src/exec_shell.c")
        self.assertEqual(core["status"], "ready")
        self.assertEqual(len(core["entries"]), 1)
        self.assertEqual(core["entries"][0]["status"], "unresolved")
        self.assertEqual(core["entries"][0]["reason"], "not_in_repo")
        with GraphQuery(db) as query:
            self.assertEqual(query.get_execution(
                include_execution=True, file="src/exec_shell.c"), core)
        self.assertEqual(cli.run(cli.build_parser().parse_args([
            "execution", str(root), "--database", str(db),
            "--include-execution", "--file", "src/exec_shell.c"])), core)
        slice_value = build_fact_slice(
            root, db, request=FactSliceRequest(
                "explain", {"kind": "file", "path": "src/exec_shell.c"},
                include_execution=True))
        self.assertEqual(slice_value["execution"], core)
        self.assertEqual(slice_to_ir_v1(slice_value)["execution"], core)
        self.assertEqual(skill_api.resolve_execution_query(
            root, db, include_execution=True, file="src/exec_shell.c"), core)


if __name__ == "__main__":
    unittest.main()
