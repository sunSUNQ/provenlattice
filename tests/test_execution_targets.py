"""Issue #198 (B3): in-repo script target resolution and three-state evidence.

Inputs are parsed as data only; no command is executed. The fixture mirrors the
D2 command-execution shapes (C/C++ ``system``/``popen``/``std::system`` and
Java ``Runtime.exec``/``ProcessBuilder``) and asserts the 12 statically
resolvable targets resolve, while runtime, external-config, out-of-repo and
ambiguous-cwd cases stay candidate/unresolved with a reason.
"""
from __future__ import annotations

import tempfile
import unittest
from collections import Counter
from pathlib import Path

from provenlattice.execution_assets import query_execution_assets
from provenlattice.execution_targets import (
    resolve_site,
    scan_script_inventory,
)
from provenlattice.graph import full_index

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


if __name__ == "__main__":
    unittest.main()
