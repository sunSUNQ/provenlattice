"""Issue #198 (B3): in-repo script target resolution and three-state evidence.

Inputs are parsed as data only; no command is executed. The fixture mirrors the
D2 command-execution shapes (C/C++ ``system``/``popen``/``std::system`` and
Java ``Runtime.exec``/``ProcessBuilder``) and asserts the 12 statically
resolvable targets resolve, while runtime, external-config, out-of-repo and
ambiguous-cwd cases stay candidate/unresolved with a reason.
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from collections import Counter
from contextlib import closing
from pathlib import Path
from unittest import mock

from provenlattice.execution_assets import MANIFEST_KEY, query_execution_assets
from provenlattice.execution_targets import (
    resolve_site,
    scan_script_inventory,
    script_inventory_digest,
)
from provenlattice.graph import full_index
from provenlattice.incremental import incremental_update

C_SOURCE = '''#include <stdio.h>
#include <stdlib.h>

static const char *PY_CMD = "python scripts/global_const.py";
static const char *UNUSED_CMD = "sh scripts/never_run.sh";

void direct_string_cases(void) {
    system("python scripts/direct.py");
    popen("sh scripts/direct.sh", "r");
}

void global_const_case(void) {
    system(PY_CMD);
}

void local_var_case(void) {
    const char *shell_cmd = "sh scripts/local_var.sh";
    popen(shell_cmd, "r");
}

void concatenated_case(void) {
    const char *prefix = "python ";
    char command[128];
    snprintf(command, sizeof(command), "%sscripts/concat.py", prefix);
    system(command);
}

void runtime_parameter_case(const char *script) {
    system(script);
}

void external_config_case(void) {
    const char *command = getenv("SCRIPT_CMD");
    system(command);
}

void negative_unused_string(void) {
    const char *not_executed = "python scripts/not_run.py";
    printf("%s\\n", not_executed);
}

void negative_unknown_cwd(void) {
    system("python tool.py");
}

void negative_outside_repo(void) {
    system("python /opt/external/tool.py");
}
'''

CPP_SOURCE = '''#include <cstdlib>
#include <string>

static const std::string CPP_PY_CMD = "python scripts/cpp_const.py";

void cpp_global_const_case() {
    std::system(CPP_PY_CMD.c_str());
}

void cpp_concatenated_case() {
    std::string command = "python " + std::string("scripts/cpp_concat.py");
    std::system(command.c_str());
}

void cpp_runtime_parameter_case(const std::string &script) {
    std::system(script.c_str());
}
'''

JAVA_SOURCE = '''package com.example;

import java.io.IOException;

public class ExecCases {
    private static final String PY_CMD = "python scripts/java_const.py";
    private static final String UNUSED_CMD = "sh scripts/java_never_run.sh";

    void runtimeExecPython() throws IOException {
        Runtime.getRuntime().exec("python scripts/java_direct.py");
    }

    void runtimeExecShell() throws IOException {
        Runtime.getRuntime().exec("sh scripts/java_direct.sh");
    }

    void processBuilderPython() throws IOException {
        new ProcessBuilder("python", "scripts/java_pb.py").start();
    }

    void globalStaticConst() throws IOException {
        Runtime.getRuntime().exec(PY_CMD);
    }

    void commandArray() throws IOException {
        String[] command = {"python", "scripts/java_array.py"};
        new ProcessBuilder(command).start();
    }

    void dynamicTarget(String target) throws IOException {
        new ProcessBuilder("python", target).start();
    }

    void negativeUnusedString() {
        String notExecuted = "python scripts/java_not_run.py";
        System.out.println(notExecuted);
    }
}
'''

EXPECTED_RESOLVED = {
    "scripts/direct.py": ("python", "python"),
    "scripts/direct.sh": ("sh", "shell"),
    "scripts/global_const.py": ("python", "python"),
    "scripts/local_var.sh": ("sh", "shell"),
    "scripts/concat.py": ("python", "python"),
    "scripts/cpp_const.py": ("python", "python"),
    "scripts/cpp_concat.py": ("python", "python"),
    "scripts/java_direct.py": ("python", "python"),
    "scripts/java_direct.sh": ("sh", "shell"),
    "scripts/java_pb.py": ("python", "python"),
    "scripts/java_const.py": ("python", "python"),
    "scripts/java_array.py": ("python", "python"),
}

RESOLVED_SCRIPTS = [
    "scripts/direct.py", "scripts/direct.sh", "scripts/global_const.py",
    "scripts/local_var.sh", "scripts/concat.py", "scripts/cpp_const.py",
    "scripts/cpp_concat.py", "scripts/java_direct.py", "scripts/java_direct.sh",
    "scripts/java_pb.py", "scripts/java_const.py", "scripts/java_array.py",
]

TOOL_PY_PATHS = sorted(
    ["scripts/tool.py", "scripts/a/tool.py", "scripts/b/tool.py", "external/tool.py"]
)


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def build_fixture(root: Path) -> None:
    write(root / "c/exec_cases.c", C_SOURCE)
    write(root / "cpp/exec_cases.cpp", CPP_SOURCE)
    write(root / "java/com/example/ExecCases.java", JAVA_SOURCE)
    for script in RESOLVED_SCRIPTS:
        write(root / script, "# script fixture\n")
    for tool in TOOL_PY_PATHS:
        write(root / tool, "# duplicate basename fixture\n")


def target_facts(database: Path) -> list[dict]:
    result = query_execution_assets(database, enabled=True)
    assert result["status"] == "ready", result
    return [fact for fact in result["facts"] if fact["kind"] == "target_resolution"]


class TargetResolutionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "repo"
        self.root.mkdir()
        build_fixture(self.root)
        self.db = Path(temp.name) / "graph.db"
        full_index(self.root, self.db, build_execution=True)
        self.facts = target_facts(self.db)

    def test_twelve_static_targets_resolve(self):
        resolved = {
            fact["payload"]["script"]: fact
            for fact in self.facts if fact["payload"]["status"] == "resolved"
        }
        self.assertEqual(set(resolved), set(RESOLVED_SCRIPTS))
        for script, (interpreter, language) in EXPECTED_RESOLVED.items():
            payload = resolved[script]["payload"]
            self.assertIsNone(payload["reason"])
            self.assertEqual(payload["interpreter"], interpreter)
            self.assertEqual(payload["target"]["path"], script)
            self.assertEqual(payload["target"]["language"], language)
            self.assertTrue(payload["evidence"]["cwd_verified"])

    def test_resolution_carries_site_file_and_line(self):
        result = query_execution_assets(self.db, enabled=True)
        by_id = {fact["id"]: fact for fact in result["facts"]}
        for fact in self.facts:
            site = by_id[fact["payload"]["site"]]
            self.assertEqual(site["kind"], "call_site")
            self.assertEqual(fact["file"], site["file"])
            self.assertEqual(fact["line"], site["line"])

    def test_c_boundary_statuses(self):
        c_facts = [f for f in self.facts if f["file"] == "c/exec_cases.c"]
        reasons = Counter(
            f["payload"]["reason"]
            for f in c_facts if f["payload"]["status"] != "resolved"
        )
        self.assertEqual(reasons["dynamic"], 1)
        self.assertEqual(reasons["external_config"], 1)
        self.assertEqual(reasons["external"], 1)
        self.assertEqual(reasons["ambiguous_cwd"], 1)

    def test_ambiguous_cwd_lists_all_candidates(self):
        ambiguous = next(
            f for f in self.facts if f["payload"]["reason"] == "ambiguous_cwd"
        )
        payload = ambiguous["payload"]
        self.assertEqual(payload["status"], "candidate")
        self.assertIsNone(payload["target"])
        self.assertFalse(payload["evidence"]["cwd_verified"])
        self.assertEqual(
            sorted(target["path"] for target in payload["targets"]), TOOL_PY_PATHS
        )

    def test_external_and_dynamic_do_not_guess(self):
        external = next(
            f for f in self.facts if f["payload"]["reason"] == "external"
        )
        self.assertEqual(external["payload"]["status"], "unresolved")
        self.assertEqual(external["payload"]["targets"], [])
        dynamic = [f for f in self.facts if f["payload"]["reason"] == "dynamic"]
        self.assertTrue(dynamic)
        for fact in dynamic:
            self.assertEqual(fact["payload"]["status"], "unresolved")
            self.assertEqual(fact["payload"]["targets"], [])
            self.assertIsNone(fact["payload"]["script"])

    def test_cpp_and_java_boundaries(self):
        cpp = [f for f in self.facts if f["file"] == "cpp/exec_cases.cpp"]
        cpp_reasons = Counter(
            f["payload"]["reason"] for f in cpp if f["payload"]["status"] != "resolved"
        )
        self.assertEqual(cpp_reasons["dynamic"], 1)
        java = [f for f in self.facts if f["file"] == "java/com/example/ExecCases.java"]
        java_reasons = Counter(
            f["payload"]["reason"] for f in java if f["payload"]["status"] != "resolved"
        )
        self.assertEqual(java_reasons["dynamic"], 1)
        self.assertEqual(len([f for f in java if f["payload"]["status"] == "resolved"]), 5)

    def test_unused_strings_produce_no_site(self):
        result = query_execution_assets(self.db, enabled=True)
        sites = [f for f in result["facts"] if f["kind"] == "call_site"]
        commands = {
            " ".join(a["value"] for a in f["payload"]["arguments"] if a["value"])
            for f in sites
        }
        self.assertNotIn("python scripts/not_run.py", commands)
        self.assertNotIn("python scripts/java_not_run.py", commands)

    def test_no_calls_relations_minted(self):
        result = query_execution_assets(self.db, enabled=True)
        self.assertEqual(result["relations"], [])


class InventoryAndResolveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "repo"
        self.root.mkdir()

    def test_scan_script_inventory_scope(self):
        write(self.root / "scripts/a.py", "# python\n")
        write(self.root / "scripts/b.sh", "# shell\n")
        write(self.root / "scripts/c.bash", "# shell\n")
        write(self.root / "scripts/README.txt", "text\n")
        write(self.root / "src/main.c", "int main(){return 0;}\n")
        write(self.root / ".git/config", "ignored\n")
        write(self.root / "venv/lib/x.py", "# ignored\n")
        inventory = scan_script_inventory(self.root)
        self.assertEqual(
            sorted(inventory),
            ["scripts/a.py", "scripts/b.sh", "scripts/c.bash"],
        )
        self.assertEqual(inventory["scripts/a.py"], "python")
        self.assertEqual(inventory["scripts/b.sh"], "shell")

    def test_resolve_site_three_states(self):
        inventory = {
            "scripts/run.py": "python",
            "scripts/run.sh": "shell",
            "a/tool.py": "python",
            "b/tool.py": "python",
        }
        resolved = resolve_site(
            {"id": "execution:c/x.c:1:system", "kind": "call_site",
             "file": "c/x.c", "line": 3, "exec_api": "system",
             "arguments": [{"value": "python scripts/run.py", "reason": None}]},
            inventory,
        )
        self.assertEqual(resolved["status"], "resolved")
        self.assertEqual(resolved["target"]["path"], "scripts/run.py")

        ambiguous = resolve_site(
            {"id": "execution:c/x.c:1:system", "kind": "call_site",
             "file": "c/x.c", "line": 4, "exec_api": "system",
             "arguments": [{"value": "python tool.py", "reason": None}]},
            inventory,
        )
        self.assertEqual(ambiguous["status"], "candidate")
        self.assertEqual(ambiguous["reason"], "ambiguous_cwd")

        dynamic = resolve_site(
            {"id": "execution:c/x.c:1:system", "kind": "call_site",
             "file": "c/x.c", "line": 5, "exec_api": "system",
             "arguments": [{"value": None, "reason": "runtime_parameter"}]},
            inventory,
        )
        self.assertEqual(dynamic["status"], "unresolved")
        self.assertEqual(dynamic["reason"], "dynamic")


class IncrementalInventoryInvalidationTests(unittest.TestCase):
    """Issue #202: shell-only target inventory changes invalidate reuse."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)

    def make_repo(self, name, command, files):
        root = self.tmp / name
        write(root / "src/exec.c",
              '#include <stdlib.h>\nvoid run(void){ system("%s"); }\n' % command)
        for rel, text in files.items():
            write(root / rel, text)
        db = self.tmp / f"{name}.db"
        full_index(root, db, build_execution=True)
        return root, db

    def targets(self, database):
        result = query_execution_assets(database, enabled=True)
        self.assertEqual(result["status"], "ready")
        return result, [
            fact for fact in result["facts"]
            if fact["kind"] == "target_resolution"]

    def target_summary(self, database):
        _, facts = self.targets(database)
        return [
            (fact["payload"]["status"], fact["payload"]["reason"],
             (fact["payload"]["target"] or {}).get("path"),
             sorted(item["path"] for item in fact["payload"]["targets"]))
            for fact in facts]

    def assert_matches_fresh_full(self, root, database):
        fresh_db = self.tmp / f"fresh-{database.stem}.db"
        full_index(root, fresh_db, build_execution=True)
        inc_result, inc_facts = self.targets(database)
        full_result, full_facts = self.targets(fresh_db)
        self.assertEqual(inc_facts, full_facts)
        self.assertEqual(inc_result["relations"], full_result["relations"])
        self.assertEqual(inc_result["manifest"]["asset_digest"],
                         full_result["manifest"]["asset_digest"])

    def base_counts(self, database):
        with closing(sqlite3.connect(database)) as conn:
            return {
                table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                for table in ("nodes", "edges", "raw_references", "files")}

    def test_static_target_dynamic_tail(self):
        root, db = self.tmp / "jobs", self.tmp / "jobs.db"
        write(root / "jobs/start.sh", "# fixture\n")
        write(root / "other/start.sh", "# same basename\n")
        write(root / "src/launch.c", '''void run(char *v) {
    char buf[64];
    snprintf(buf, sizeof(buf), "sh jobs/start.sh --name %s", v);
    system(buf);
}''')
        write(root / "src/stream.cpp", '''void run(const std::string &v) {
    std::string cmd = std::string("sh ./jobs/start.sh ") + "--name=" + v + " --quiet";
    popen(cmd.c_str(), "r");
}''')
        write(root / "src/Launch.java", '''class Launch {
    void run(String v) throws Exception {
        String[] args = {"sh", "jobs/start.sh", "--name", v};
        Runtime.getRuntime().exec(args);
        new ProcessBuilder("sh", "jobs/start.sh", v, "--quiet").start();
        String unused = "sh jobs/start.sh " + v;
    }
}''')
        full_index(root, db, build_execution=True)
        result, facts = self.targets(db)
        self.assertEqual(result["relations"], [])
        sites = {f["id"]: f["payload"] for f in result["facts"] if f["kind"] == "call_site"}
        self.assertEqual(len(sites), 4)
        self.assertCountEqual([(f["payload"]["api"], f["line"]) for f in facts], [
            ("system", 4), ("popen", 3), ("Runtime.exec", 4), ("ProcessBuilder.start", 5)])
        for fact in facts:
            target = fact["payload"]
            with self.subTest(api=target["api"]):
                self.assertEqual(target["status"], "resolved")
                self.assertEqual(target["script"], "jobs/start.sh")
                self.assertEqual(target["target"]["path"], "jobs/start.sh")
                self.assertEqual(target["targets"], [target["target"]])
                self.assertEqual(target["evidence"], {
                    "command": None, "cwd_verified": True, "path_basis": "repo_relative"})
                args = sites[target["site"]]["arguments"]
                dynamic, = [arg for arg in args if arg["value"] is None]
                self.assertEqual(dynamic["reason"], "runtime_parameter")
                self.assertTrue(any(s["name"] == "v" and s["kind"] == "parameter"
                                    for s in dynamic["sources"]))
        self.assertTrue(incremental_update(root, db, build_execution=True)["execution"]["reused"])
        (root / "jobs/start.sh").unlink()
        incremental_update(root, db, build_execution=True)
        self.assertEqual(self.target_summary(db), [("unresolved", "not_in_repo", None, [])] * 4)
        self.assert_matches_fresh_full(root, db)
        write(root / "src/jobs/start.sh", "# source-relative\n")
        incremental_update(root, db, build_execution=True)
        self.assertEqual(self.target_summary(db), [
            ("resolved", None, "src/jobs/start.sh", ["src/jobs/start.sh"])] * 4)
        self.assert_matches_fresh_full(root, db)
        write(root / "jobs/start.sh", "# second plausible cwd\n")
        incremental_update(root, db, build_execution=True)
        self.assertEqual(self.target_summary(db), [
            ("candidate", "ambiguous", None, ["jobs/start.sh", "src/jobs/start.sh"])] * 4)
        self.assert_matches_fresh_full(root, db)
        source = root / "src/launch.c"
        write(source, source.read_text(encoding="utf-8").replace(" --name %s", "%s"))
        incremental_update(root, db, build_execution=True)
        self.assertEqual(self.target_summary(db).count(("unresolved", "dynamic", None, [])), 1)
        self.assert_matches_fresh_full(root, db)

    def test_dynamic_target_boundaries(self):
        root, db = self.tmp / "bounds", self.tmp / "bounds.db"
        write(root / "jobs/start.sh", "# fixture\n")
        write(root / "src/run.c", '''void run(char *v) {
    char a[17], b[64], c[64], d[64];
    snprintf(a, sizeof(a), "sh jobs/start.sh %s", v);
    system(a);
    snprintf(b, sizeof(b), "sh jobs/start.sh%s", v);
    system(b);
    snprintf(c, sizeof(c), "sh %s jobs/start.sh", v);
    system(c);
    snprintf(d, sizeof(d), "sh jobs/start.sh %d", 2);
    system(d);
}''')
        write(root / "src/run.cpp", r'''void run(std::string v, int offset) {
    std::system((std::string("sh jobs/start.sh") + v).c_str());
    std::system((std::string("sh jobs/start.sh\\ ") + v).c_str());
    std::system((std::string("sh jobs/start.sh") + v + " ").c_str());
    std::system("sh jobs/start.sh " + offset);
}''')
        write(root / "src/Run.java", '''class Run {
    void run(String v) throws Exception {
        Runtime.getRuntime().exec(new String[]{v, "jobs/start.sh"});
        Runtime.getRuntime().exec(new String[]{"sh", "jobs/start.sh", v}, null, new File(v));
        ProcessBuilder pb = new ProcessBuilder("sh", "jobs/start.sh", v);
        pb.directory(new File(v));
        pb.start();
        new ProcessBuilder("sh", "jobs/start.sh ", v).start();
        new ProcessBuilder("sh", "jobs/start.sh" + v, "jobs/start.sh").start();
    }
}''')
        full_index(root, db, build_execution=True)
        _, facts = self.targets(db)
        self.assertEqual(len(facts), 13)
        for fact in facts:
            target = fact["payload"]
            with self.subTest(file=fact["file"], line=fact["line"]):
                self.assertEqual(target["status"], "unresolved")
                self.assertIsNone(target["target"])
                self.assertEqual(target["targets"], [])

    def test_sh_add_remove_reuse_matches_full_and_base_unchanged(self):
        root, db = self.make_repo(
            "sh_lifecycle", "sh lib/run.sh", {"lib/run.sh": "echo hi\n"})
        self.assertEqual(self.target_summary(db),
                         [("resolved", None, "lib/run.sh", ["lib/run.sh"])])
        counts = self.base_counts(db)

        (root / "lib/run.sh").unlink()
        removed = incremental_update(root, db, build_execution=True)
        self.assertFalse(removed["changed"])
        self.assertFalse(removed["execution"]["reused"])
        self.assertEqual(removed["execution"]["reason"], "script_inventory_changed")
        self.assertEqual(removed["execution"]["status"], "ready")
        self.assertEqual(self.target_summary(db),
                         [("unresolved", "not_in_repo", None, [])])
        self.assertEqual(self.base_counts(db), counts)
        self.assert_matches_fresh_full(root, db)

        reused = incremental_update(root, db, build_execution=True)
        self.assertFalse(reused["changed"])
        self.assertTrue(reused["execution"]["reused"])
        self.assertEqual(reused["execution"]["cost_ms"], 0.0)
        self.assertEqual(self.target_summary(db),
                         [("unresolved", "not_in_repo", None, [])])

        write(root / "lib/run.sh", "echo hi\n")
        added = incremental_update(root, db, build_execution=True)
        self.assertFalse(added["changed"])
        self.assertFalse(added["execution"]["reused"])
        self.assertEqual(added["execution"]["reason"], "script_inventory_changed")
        self.assertEqual(self.target_summary(db),
                         [("resolved", None, "lib/run.sh", ["lib/run.sh"])])
        self.assertEqual(self.base_counts(db), counts)
        self.assert_matches_fresh_full(root, db)

    def test_bash_rename_and_candidate_set_changes_match_full(self):
        root, db = self.make_repo(
            "bash_rename", "bash scripts/run.bash",
            {"scripts/run.bash": "echo hi\n"})
        (root / "scripts/run.bash").rename(root / "scripts/run.archived")
        renamed = incremental_update(root, db, build_execution=True)
        self.assertFalse(renamed["changed"])
        self.assertFalse(renamed["execution"]["reused"])
        self.assertEqual(renamed["execution"]["reason"], "script_inventory_changed")
        self.assertEqual(self.target_summary(db),
                         [("unresolved", "not_in_repo", None, [])])
        self.assert_matches_fresh_full(root, db)

        root, db = self.make_repo(
            "candidate_changes", "sh tool.sh",
            {"lib/tool.sh": "#\n", "plugins/tool.sh": "#\n"})
        self.assertEqual(self.target_summary(db), [(
            "candidate", "ambiguous_cwd", None,
            ["lib/tool.sh", "plugins/tool.sh"])])
        write(root / "scripts/tool.sh", "#\n")
        grow = incremental_update(root, db, build_execution=True)
        self.assertFalse(grow["changed"])
        self.assertFalse(grow["execution"]["reused"])
        self.assertEqual(grow["execution"]["reason"], "script_inventory_changed")
        self.assertEqual(self.target_summary(db), [(
            "candidate", "ambiguous_cwd", None,
            ["lib/tool.sh", "plugins/tool.sh", "scripts/tool.sh"])])
        self.assert_matches_fresh_full(root, db)

        (root / "lib/tool.sh").unlink()
        shrink = incremental_update(root, db, build_execution=True)
        self.assertFalse(shrink["changed"])
        self.assertFalse(shrink["execution"]["reused"])
        self.assertEqual(self.target_summary(db), [(
            "candidate", "ambiguous_cwd", None,
            ["plugins/tool.sh", "scripts/tool.sh"])])
        self.assert_matches_fresh_full(root, db)

        (root / "plugins/tool.sh").unlink()
        unique = incremental_update(root, db, build_execution=True)
        self.assertFalse(unique["changed"])
        self.assertFalse(unique["execution"]["reused"])
        self.assertEqual(self.target_summary(db), [(
            "candidate", "unknown_cwd", None, ["scripts/tool.sh"])])
        self.assert_matches_fresh_full(root, db)

        (root / "scripts/tool.sh").unlink()
        zero = incremental_update(root, db, build_execution=True)
        self.assertFalse(zero["changed"])
        self.assertFalse(zero["execution"]["reused"])
        self.assertEqual(self.target_summary(db),
                         [("unresolved", "not_in_repo", None, [])])
        self.assert_matches_fresh_full(root, db)

    def test_legacy_manifest_without_inventory_digest_rebuilds_then_reuses(self):
        root, db = self.make_repo(
            "legacy_manifest", "sh lib/run.sh", {"lib/run.sh": "echo hi\n"})
        with closing(sqlite3.connect(db)) as conn:
            row = conn.execute(
                "SELECT repo_id, metadata FROM repositories LIMIT 1").fetchone()
            metadata = json.loads(row[1] or "{}")
            metadata[MANIFEST_KEY].pop("script_inventory_digest", None)
            conn.execute(
                "UPDATE repositories SET metadata=? WHERE repo_id=?",
                (json.dumps(metadata, sort_keys=True), row[0]))
            conn.commit()
        rebuilt = incremental_update(root, db, build_execution=True)
        self.assertFalse(rebuilt["changed"])
        self.assertFalse(rebuilt["execution"]["reused"])
        self.assertEqual(rebuilt["execution"]["reason"], "script_inventory_changed")
        stored = query_execution_assets(db, enabled=True)["manifest"]
        self.assertEqual(stored["script_inventory_digest"],
                         script_inventory_digest(root))
        reused = incremental_update(root, db, build_execution=True)
        self.assertTrue(reused["execution"]["reused"])
        self.assertEqual(reused["execution"]["cost_ms"], 0.0)

    def test_default_off_does_not_scan_inventory_or_touch_extension(self):
        root, db = self.make_repo(
            "default_off", "sh lib/run.sh", {"lib/run.sh": "echo hi\n"})
        before = query_execution_assets(db, enabled=True)["manifest"]
        (root / "lib/run.sh").unlink()
        with mock.patch(
                "provenlattice.incremental.script_inventory_digest",
                side_effect=AssertionError("default-off must not scan")), \
             mock.patch(
                "provenlattice.execution_targets.scan_script_inventory",
                side_effect=AssertionError("default-off must not scan")):
            update = incremental_update(root, db, build_execution=False)
            other_db = self.tmp / "off_full.db"
            full_index(root, other_db, build_execution=False)
        self.assertFalse(update["changed"])
        self.assertNotIn("execution", update)
        after = query_execution_assets(db, enabled=True)["manifest"]
        self.assertEqual(before, after)

    def test_d2_twelve_static_and_boundary_contract_preserved_after_shell_change(self):
        root = self.tmp / "d2_contract"
        root.mkdir()
        build_fixture(root)
        db = self.tmp / "d2_contract.db"
        full_index(root, db, build_execution=True)
        _, facts = self.targets(db)
        self.assertEqual(sum(1 for fact in facts
                             if fact["payload"]["status"] == "resolved"), 12)
        (root / "scripts/direct.sh").rename(root / "scripts/direct.archived")
        update = incremental_update(root, db, build_execution=True)
        self.assertFalse(update["changed"])
        self.assertFalse(update["execution"]["reused"])
        self.assertEqual(update["execution"]["reason"], "script_inventory_changed")
        _, facts = self.targets(db)
        resolved = [fact for fact in facts if fact["payload"]["status"] == "resolved"]
        self.assertEqual(len(resolved), 11)
        missing = [fact for fact in facts
                   if fact["payload"]["script"] == "scripts/direct.sh"]
        self.assertEqual(len(missing), 1)
        self.assertEqual(missing[0]["payload"]["status"], "unresolved")
        self.assertEqual(missing[0]["payload"]["reason"], "not_in_repo")
        ambiguous = [fact for fact in facts
                     if fact["payload"]["reason"] == "ambiguous_cwd"]
        self.assertEqual(len(ambiguous), 1)
        self.assertEqual(len(ambiguous[0]["payload"]["targets"]), len(TOOL_PY_PATHS))
        self.assert_matches_fresh_full(root, db)


if __name__ == "__main__":
    unittest.main()
