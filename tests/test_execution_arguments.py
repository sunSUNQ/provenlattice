"""B2 static command facts. Inputs are parsed as data only."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from provenlattice.execution_arguments import extract_execution_arguments
from provenlattice.execution_assets import query_execution_assets
from provenlattice.graph import full_index
from provenlattice.incremental import incremental_update
from provenlattice.scanner import scan_repository
from tests.test_execution_assets import base_snapshot


class CommandTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name) / "repo"
        self.root.mkdir()
        self.db = self.root.parent / "test.db"

    def sites(self, name, source):
        (self.root / name).write_text(source, encoding="utf-8")
        return extract_execution_arguments(scan_repository(self.root))

    def values(self, sites):
        return [[a["value"] for a in site["arguments"]] for site in sites]

    def test_c_constant_and_shadow(self):
        sites = self.sites("a.c", '''static const char *cmd = "py " "global.py";
void launch(char *p) {
    system(cmd);
    { const char *cmd = "sh local.sh"; popen(cmd, "r"); }
    const char *ref = cmd;
    system(ref);
    system(p);
    system(getenv("COMMAND"));
}''')
        self.assertEqual([s["line"] for s in sites], [3, 4, 6, 7, 8])
        self.assertEqual(self.values(sites), [
            ["py global.py"], ["sh local.sh"], ["py global.py"], [None], [None]])
        self.assertEqual([s["boundary_reason"] for s in sites[-2:]],
                         ["runtime_parameter", "external_config"])
        self.assertEqual([(o["name"], o["line"]) for o in
                          sites[2]["arguments"][0]["sources"] if o["name"]],
                         [("ref", 5), ("cmd", 1)])

    def test_cpp_popen_and_string(self):
        sites = self.sites("m.cpp", '''const std::string cmd = "py ";
void start(const std::string &p) {
    std::string arg = cmd + std::string("run.py");
    popen(arg.c_str(), "r");
    std::system(p.c_str());
    std::string other("sh run.sh");
    std::system(other.c_str());
}''')
        self.assertEqual([s["exec_api"] for s in sites], ["popen", "std::system", "std::system"])
        self.assertEqual(self.values(sites), [["py run.py"], [None], ["sh run.sh"]])
        self.assertEqual(sites[1]["boundary_reason"], "runtime_parameter")

    def test_system_macro_sources(self):
        for suffix, api in (("c", "system"), ("cpp", "std::system")):
            with self.subTest(language=suffix):
                name = "macro." + suffix
                sites = self.sites(name, f'''#define MSG "one"
#define TAIL "two"
void f() {{
    {api}("echo plain");
    {api}("echo " MSG);
    {api}("echo " MSG TAIL);
    {api}("echo " MSG " " TAIL);
    {api}("echo " UNKNOWN);
}}''')
                self.assertEqual([(s["file"], s["line"], s["exec_api"]) for s in sites],
                                 [(name, line, api) for line in range(4, 9)])
                self.assertEqual(self.values(sites), [
                    ["echo plain"], ["echo one"], ["echo onetwo"], ["echo one two"], [None]])
                sources = sites[2]["arguments"][0]["sources"]
                self.assertEqual([(o["kind"], o["name"], o["line"]) for o in sources], [
                    ("literal", "", 6), ("macro_reference", "MSG", 6),
                    ("macro_definition", "MSG", 1), ("macro_reference", "TAIL", 6),
                    ("macro_definition", "TAIL", 2)])
                self.assertEqual(sites[-1]["boundary_reason"], "unknown_macro")
                self.assertEqual([o["expression"] for o in sites[-1]["arguments"][0]["sources"]],
                                 ['"echo "', "UNKNOWN"])
                (self.root / name).unlink()

    def test_system_macro_uncertain_definitions(self):
        sites = self.sites("bindings.cpp", '''void early() { std::system("echo " MSG); }
#define MSG "yes"
#undef UNRELATED
void known() { std::system /*api*/ ("echo " /*comment*/ MSG); }
#undef MSG
void later() { std::system("echo " MSG); }
#ifdef DEBUG
#define MSG "maybe"
#endif
void conditional() { std::system("echo " MSG); }
#define OTHER get_value()
void unsupported() { std::system("echo " OTHER); }''')
        self.assertEqual(self.values(sites), [[None], ["echo yes"], [None], [None], [None]])
        self.assertEqual(sites[-1]["boundary_reason"], "unsupported_macro")

    def test_system_macro_error_boundary(self):
        self.assertEqual(self.sites("custom.cpp", '''int system(const char *s) {return 0;}
void f() { system("echo " MSG); }'''), [])
        sites = self.sites("invalid.cpp", '''void f() {
    const char *text = "echo " MSG;
    std::system("echo " text);
    std::system("echo ", MSG);
    std::system("echo " MSG, "extra");
    std::system("echo " MSG +);
    std::system("echo " @ MSG);
    std::system("echo ",);
    other::system("echo " MSG);
    sizeof(std::system("echo " MSG));
    popen("echo ok", "r");
}''')
        self.assertEqual([s["exec_api"] for s in sites], ["popen"])
        self.assertEqual(self.values(sites), [["echo ok"]])

    def test_system_macro_missing_delimiter(self):
        self.assertEqual(self.sites("broken.cpp", 'void f(){std::system("echo " MSG;}'), [])

    def test_system_macro_incremental_edit(self):
        path = self.root / "run.cpp"
        for index, word in enumerate(("first", "second")):
            path.write_text(f'''#define WORD "{word}"
void helper() {{}}
void run() {{ helper(); std::system("echo " WORD); }}
''', encoding="utf-8")
            if not index:
                full_index(self.root, self.db)
                calls = base_snapshot(self.db)["calls"]
                self.assertTrue(calls)
                full_index(self.root, self.db, build_execution=True)
            else:
                incremental_update(self.root, self.db, build_execution=True)
            fresh = self.root.parent / f"fresh{index}.db"
            full_index(self.root, fresh, build_execution=True)
            actual, expected = [query_execution_assets(d, enabled=True) for d in (self.db, fresh)]
            self.assertEqual(actual["facts"], expected["facts"])
            self.assertEqual(actual["manifest"]["asset_digest"], expected["manifest"]["asset_digest"])
            sites = [f["payload"] for f in actual["facts"] if f["kind"] == "call_site"]
            self.assertEqual(self.values(sites), [["echo " + word]])
            self.assertEqual(base_snapshot(self.db)["calls"], calls)
            self.assertEqual(base_snapshot(fresh)["calls"], calls)

    def test_dynamic_prefix_is_evidence_not_a_constant(self):
        sites = self.sites("launch.c", '''void run(char *value) {
    char cmd[64];
    snprintf(cmd, sizeof(cmd), "sh %s --name %s", "jobs/start.sh", value);
    system(cmd);
    cmd[0] = 'x';
    system(cmd);
}''')
        arg, changed = [s["arguments"][0] for s in sites]
        self.assertIsNone(arg["value"])
        self.assertEqual(arg["reason"], "runtime_parameter")
        self.assertEqual(arg["static_prefix"], "sh jobs/start.sh --name ")
        self.assertEqual([(s["kind"], s["line"]) for s in arg["sources"]],
                         [("snprintf", 3), ("local", 2), ("literal", 3),
                          ("literal", 3), ("parameter", 1)])
        self.assertNotIn("static_prefix", changed)
        self.assertEqual(changed["reason"], "reassigned")

    def test_format_bounded_and_dynamic(self):
        sites = self.sites("m.c", '''void f(char *input, int flag) {
    char ok[40], tiny[2], dyn[30], maybe[32];
    const char *prefix = "python ";
    snprintf(ok, sizeof(ok), "%s%s", prefix, "a.py");
    system(ok);
    snprintf(tiny, 2, "%s", "tool");
    system(tiny);
    snprintf(dyn, 30, "%s", input);
    system(dyn);
    if (flag) snprintf(maybe, sizeof(maybe), "foo");
    system(maybe);
}''')
        self.assertEqual(self.values(sites), [["python a.py"], [None], [None], [None]])
        evidence = sites[0]["arguments"][0]["sources"]
        self.assertEqual(evidence[0]["kind"], "snprintf")
        self.assertEqual({e["line"] for e in evidence}, {2, 3, 4})
        self.assertTrue(all(s["boundary_reason"] for s in sites[1:]))

    def test_java_array_builder_and_exec_overload(self):
        sites = self.sites("A.java", '''class A {
    static final String BASE = "scripts/";
    void f(String input) throws Exception {
        String[] args = new String[]{"py", BASE + "demo.py"};
        Runtime rt = Runtime.getRuntime();
        rt.exec(args, null);
        ProcessBuilder pb = new ProcessBuilder(args);
        pb.start();
        new ProcessBuilder("sh", input).start();
        new ProcessBuilder("unused");
        new ProcessBuilder().command("sh", "b.sh").start();
    }
}''')
        self.assertEqual([s["line"] for s in sites], [6, 8, 9, 11])
        self.assertEqual(self.values(sites), [
            ["py", "scripts/demo.py"], ["py", "scripts/demo.py"],
            ["sh", None], ["sh", "b.sh"]])
        self.assertEqual([a["index"] for a in sites[0]["arguments"]], [0, 1])
        self.assertEqual({o["line"] for o in sites[0]["arguments"][1]["sources"]}, {2, 4})
        path = sites[1]["arguments"][1]["sources"]
        self.assertEqual({o["line"] for o in path}, {2, 4, 7})
        self.assertEqual([(o["name"], o["line"]) for o in path if o["name"]],
                         [("pb", 7), ("args", 4), ("BASE", 2)])
        self.assertEqual(sites[2]["boundary_reason"], "runtime_parameter")

    def test_reassignment_not_guessed(self):
        sites = self.sites("A.java", '''class A {
    void f(boolean flag, String input) throws Exception {
        String x = "cmd";
        if (flag) x = input;
        Runtime.getRuntime().exec(x);
        String[] a = {"a","b"};
        a[1] = input;
        new ProcessBuilder(a).start();
        ProcessBuilder pb = new ProcessBuilder("old");
        if (flag) pb.command("new");
        pb.start();
    }
}''')
        self.assertEqual(self.values(sites), [[None], [None], [None]])
        self.assertTrue(all(s["boundary_reason"] for s in sites))

    def test_mutated_string_is_not_the_initializer(self):
        sites = self.sites("a.cpp", '''void run(const std::string &suffix) {
    std::string cmd = "python ";
    cmd.append(suffix);
    std::system(cmd.c_str());
    std::system(suffix.c_str());
}''')
        self.assertEqual(self.values(sites), [[None], [None]])
        self.assertEqual(sites[0]["boundary_reason"], "possible_write")
        source = sites[1]["arguments"][0]["sources"][0]
        self.assertEqual((source["kind"], source["name"], source["line"]),
                         ("parameter", "suffix", 1))

    def test_field_visibility_and_parameter_shadow(self):
        sites = self.sites("Main.java", '''class Main {
    void a() throws Exception { Runtime.getRuntime().exec(CMD); }
    void b(String CMD) throws Exception { Runtime.getRuntime().exec(CMD); }
    static final String CMD = "py static.py";
}''')
        self.assertEqual(self.values(sites), [["py static.py"], [None]])
        self.assertEqual(sites[1]["boundary_reason"], "runtime_parameter")

    def test_no_false_api(self):
        self.assertEqual(self.sites("a.c", '''int system(const char *s) {return 0;}
void f() {system("custom"); sizeof(popen("ignored","r"));}'''), [])
        self.assertEqual(self.sites("b.cpp", '''void f(T t) {
    t.popen("a","r"); other::system("x"); const char *u="unused";
}'''), [])
        self.assertEqual(self.sites("A.java", '''class Runtime {} class ProcessBuilder {}
class A { void f(Other x) {
    x.exec("fake"); x.start(); Runtime.getRuntime().exec("fake");
    new ProcessBuilder("fake").start();
} }'''), [])

    def test_edit_incremental_and_disabled(self):
        file = self.root / "main.c"
        def source(value):
            return ('const char *cmd = "' + value + '";\n'
                    'void helper(void) {}\nvoid run(void) { helper(); system(cmd); }\n')
        file.write_text(source("first"), encoding="utf-8")
        with patch("provenlattice.execution_arguments.extract_execution_arguments",
                   side_effect=AssertionError("disabled")) as mock:
            result = full_index(self.root, self.db)
            mock.assert_not_called()
            self.assertNotIn("execution", result)
        before = base_snapshot(self.db)["calls"]
        self.assertTrue(before)
        full_index(self.root, self.db, build_execution=True, execution_input_version=1,
                   execution_provider=lambda *_: ([], []))
        self.assertEqual(query_execution_assets(self.db, enabled=True)["status"], "stale")
        incremental_update(self.root, self.db, build_execution=True)
        self.assertEqual(query_execution_assets(self.db)["facts"], [])
        self.assertEqual(query_execution_assets(self.db, enabled=True)["facts"][0]
                         ["payload"]["arguments"][0]["value"], "first")
        for content in [source("second"), source("second").replace("system(cmd)", 'system("third")'),
                        source("fourth").replace("system(cmd);", "")]:
            file.write_text(content, encoding="utf-8")
            incremental_update(self.root, self.db, build_execution=True)
            fresh = self.root.parent / "fresh.db"
            full_index(self.root, fresh, build_execution=True)
            new, ref = [query_execution_assets(d, enabled=True) for d in (self.db, fresh)]
            self.assertEqual(new["facts"], ref["facts"])
            self.assertEqual(new["relations"], [])
            self.assertEqual(new["manifest"]["asset_digest"], ref["manifest"]["asset_digest"])
            self.assertEqual(base_snapshot(self.db)["calls"], before)
        self.assertEqual(new["status"], "built_empty")

    def test_source_changed_after_scan(self):
        path = self.root / "site.c"
        path.write_text('void f(){system("a");}', encoding="utf-8")
        sources = scan_repository(self.root)
        path.write_text('void f(){system("b");}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "source changed"):
            extract_execution_arguments(sources)

    def test_isolated_process_large_cpp_extraction_does_not_crash(self):
        repo = self.root.parent / "d3_like_repo"
        repo.mkdir()
        lines = ["#include <stdlib.h>", "// system"]
        for index in range(120):
            params = ", ".join(f"int p{index}_{item}" for item in range(3))
            lines.extend([
                f"void fn_{index}({params}) {{",
                f"  int value_{index} = p{index}_0 + 1;",
                "}",
            ])
        call_line = len(lines) + 1
        call_text = '  void run(void) { system("true"); }'
        lines.append(call_text)
        (repo / "big.cc").write_bytes(("\r\n".join(lines) + "\r\n").encode("utf-8"))
        script = (
            "import json, sys\n"
            "from pathlib import Path\n"
            "from provenlattice.scanner import scan_repository\n"
            "from provenlattice.execution_arguments import extract_execution_arguments\n"
            "facts = extract_execution_arguments(scan_repository(Path(sys.argv[1])))\n"
            "print(json.dumps(facts))\n"
        )
        env = dict(os.environ)
        source_root = str(Path(__file__).resolve().parents[1] / "src")
        env["PYTHONPATH"] = source_root + os.pathsep + env.get("PYTHONPATH", "")
        completed = subprocess.run(
            [sys.executable, "-X", "faulthandler", "-c", script, str(repo)],
            capture_output=True, text=True, timeout=120, env=env,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr[-2000:])
        facts = json.loads(completed.stdout.strip().splitlines()[-1])
        self.assertEqual(len(facts), 1)
        self.assertEqual(facts[0]["exec_api"], "system")
        self.assertEqual(facts[0]["line"], call_line)
        self.assertEqual(facts[0]["column"], call_text.index("system") + 1)
        self.assertEqual(facts[0]["arguments"][0]["value"], "true")
