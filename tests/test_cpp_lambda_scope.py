# Issue #227 permanent regression matrix: local lambda lexical scope,
# call-shape gate, cross-file isolation, declaration order, and version
# gates. Maps to REG-003-E 09_FROZEN_REGRESSION_MATRIX (G01-G16 / M01-M06 /
# E11-T / E7-T / I01).
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from provenlattice.graph import full_index
from provenlattice.incremental import incremental_update
from provenlattice.parsing.cpp import (
    CppTreeSitterParser,
    tree_sitter_c,
    tree_sitter_cpp,
)
from provenlattice.resolver import CALL_KIND_VERSION

HAS_CPP_GRAMMARS = tree_sitter_c is not None and tree_sitter_cpp is not None


def write(root: Path, relative: str, value: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf-8")


@unittest.skipUnless(HAS_CPP_GRAMMARS, "tree-sitter-c and tree-sitter-cpp are required")
class LambdaScopeGateTests(unittest.TestCase):
    """Single-file shape gates: G02-G06, G09-G13 (bare vs qualified calls)."""

    FIXTURE = """namespace ns {
int g() { return 1; }
struct Type { static int m() { return 2; } };
struct O { int m() { return 3; } };
void f() {
  auto g = [&](int b) { return b; };      // local lambda g (line 6)
  auto m = [&](int b) { return b; };      // local lambda m (line 7)
  g(1);                                    // G01: bare -> local g (line 8)
  ::g();                                   // G02: qualified -> global (line 9)
  ns::g();                                 // G03: qualified -> global (line 10)
  Type::m();                               // G04: static-qualified (line 11)
  O o; o.m();                              // G05: member (line 12)
  O* p = &o; p->m();                       // G06: pointer member (line 13)
}
void h() {
  {
    auto g = [&](int b) { return b; };     // inner-block lambda g (line 17)
    g(1);                                  // inside block: local (line 18)
  }
  g();                                     // G09: after block -> global (line 20)
}
void k() {
  g();                                     // binds global g (line 23)
  q(); auto q = [&](){ return 1; }; q();   // G11 first / G12 second (line 24)
}
}
"""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "repo"
        write(self.root, "src/f.cc", self.FIXTURE)
        self.database = Path(self.temp.name) / "graph.db"
        full_index(self.root, self.database)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def call(self, line: int) -> dict:
        with closing(sqlite3.connect(self.database)) as con:
            con.row_factory = sqlite3.Row
            row = con.execute(
                "SELECT rr.* FROM raw_references rr JOIN files f ON f.file_id=rr.file_id "
                "WHERE f.path='src/f.cc' AND rr.reference_type='CALLS' AND rr.start_line=? "
                "ORDER BY rr.id LIMIT 1", (line,)).fetchone()
            self.assertIsNotNone(row, f"no CALLS at line {line}")
            target = None
            if row["resolved_symbol_id"]:
                target = con.execute(
                    "SELECT qualified_name FROM nodes WHERE id=?",
                    (row["resolved_symbol_id"],)).fetchone()[0]
            result = dict(row)
            result["target"] = target
            return result

    def test_g01_bare_call_binds_local_lambda(self) -> None:
        row = self.call(8)
        self.assertEqual(row["status"], "resolved")
        self.assertEqual(row["target"], "ns.f.g")
        self.assertEqual(row["resolution_strategy"], "local_lambda_resolution")

    def test_g02_g03_qualified_calls_bind_global_not_lambda(self) -> None:
        for line in (9, 10):
            with self.subTest(line=line):
                row = self.call(line)
                self.assertEqual(row["status"], "resolved")
                self.assertEqual(row["target"], "ns.g")
                self.assertNotEqual(row["resolution_strategy"], "local_lambda_resolution")

    def test_g04_g05_g06_member_shapes_never_bind_lambda(self) -> None:
        for line in (11, 12, 13):
            with self.subTest(line=line):
                row = self.call(line)
                self.assertNotEqual(row["resolution_strategy"], "local_lambda_resolution")
                self.assertNotEqual(row.get("target"), "ns.f.m")

    def test_g09_after_block_exit_binds_global(self) -> None:
        row = self.call(20)
        self.assertEqual(row["status"], "resolved")
        self.assertEqual(row["target"], "ns.g")
        self.assertNotEqual(row["resolution_strategy"], "local_lambda_resolution")

    def test_g11_g12_same_line_declaration_order(self) -> None:
        # `q(); auto q = [&](){...}; q();` -- the first call precedes the
        # declaration on the same line: no visible local lambda and no
        # global q -> unresolved (G11); the trailing call binds the lambda
        # (G12, byte-level declaration order).
        with closing(sqlite3.connect(self.database)) as con:
            rows = con.execute(
                "SELECT rr.status, rr.resolution_strategy, "
                "(SELECT qualified_name FROM nodes WHERE id=rr.resolved_symbol_id) "
                "FROM raw_references rr JOIN files f ON f.file_id=rr.file_id "
                "WHERE f.path='src/f.cc' AND rr.reference_type='CALLS' AND rr.start_line=24 "
                "ORDER BY json_extract(rr.metadata, '$.call_byte')").fetchall()
        self.assertEqual(len(rows), 2)
        first, second = rows
        self.assertEqual(first[0], "unresolved")  # G11: never the later lambda
        self.assertEqual(second[0], "resolved")
        self.assertEqual(second[1], "local_lambda_resolution")  # G12

    def test_g23_bare_call_without_local_binds_global(self) -> None:
        # k() has no local lambda: the call reaches the global g.
        row = self.call(23)
        self.assertEqual(row["status"], "resolved")
        self.assertEqual(row["target"], "ns.g")


@unittest.skipUnless(HAS_CPP_GRAMMARS, "tree-sitter-c and tree-sitter-cpp are required")
class LambdaCrossFileIsolationTests(unittest.TestCase):
    """C1/C2 cross-file isolation: M01-M03, M05, E11-T, E7-T."""

    FILES = {
        "a_test.cc": """namespace ns {
TEST_P(Fixture, CaseA) {
  auto user_key = [&](int b) { return b; };   // line 3
  user_key(1);                                 // line 4: local binding
}
}
""",
        "b_test.cc": """namespace ns {
TEST_P(Fixture, CaseB) {
  file_meta.largest.user_key();               // line 3: member call, cross-file
  user_key(2);                                 // line 4: bare call, cross-file TEST_P
}
}
""",
        "plain_a.cc": """namespace ns {
void run() {
  auto helper = [&](int b) { return b; };
  helper(1);
}
}
""",
        "plain_b.cc": """namespace ns {
void run() {
  helper(2);                                   // same-name lambda in another file
}
int helper() { return 0; }                     // ...but a global helper exists here
}
""",
    }

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "repo"
        for rel, text in self.FILES.items():
            write(self.root, rel, text)
        self.database = Path(self.temp.name) / "graph.db"
        full_index(self.root, self.database)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def call(self, path: str, line: int) -> dict:
        with closing(sqlite3.connect(self.database)) as con:
            con.row_factory = sqlite3.Row
            row = con.execute(
                "SELECT rr.* FROM raw_references rr JOIN files f ON f.file_id=rr.file_id "
                "WHERE f.path=? AND rr.reference_type='CALLS' AND rr.start_line=? "
                "ORDER BY rr.id LIMIT 1", (path, line)).fetchone()
            self.assertIsNotNone(row)
            target = None
            target_file = None
            if row["resolved_symbol_id"]:
                node = con.execute(
                    "SELECT n.qualified_name, f.path FROM nodes n JOIN files f "
                    "ON f.file_id=n.file_id WHERE n.id=?",
                    (row["resolved_symbol_id"],)).fetchone()
                target, target_file = node[0], node[1]
            result = dict(row)
            result["target"] = target
            result["target_file"] = target_file
            return result

    def test_m01_cross_file_testp_member_call_not_captured(self) -> None:
        row = self.call("b_test.cc", 3)
        self.assertNotEqual(row["resolution_strategy"], "local_lambda_resolution")
        self.assertNotEqual(row.get("target_file"), "a_test.cc")

    def test_e7t_cross_file_bare_call_not_captured(self) -> None:
        # b_test.cc:4 is a bare call but the only same-name lambda lives in
        # another translation unit: it must not bind (M03 / E7-T).
        row = self.call("b_test.cc", 4)
        self.assertNotEqual(row["resolution_strategy"], "local_lambda_resolution")
        self.assertNotEqual(row.get("target_file"), "a_test.cc")

    def test_m02_same_file_local_binding_isolated(self) -> None:
        row = self.call("a_test.cc", 4)
        self.assertEqual(row["status"], "resolved")
        self.assertEqual(row["resolution_strategy"], "local_lambda_resolution")
        self.assertEqual(row["target_file"], "a_test.cc")

    def test_m03_plain_function_cross_file_uses_global(self) -> None:
        # plain_b.cc's run() has no local helper; its call must reach the
        # global helper() in the same file, never plain_a.cc's lambda.
        row = self.call("plain_b.cc", 3)
        self.assertEqual(row["status"], "resolved")
        self.assertNotEqual(row["resolution_strategy"], "local_lambda_resolution")
        self.assertEqual(row["target_file"], "plain_b.cc")

    def test_m05_no_global_after_scope_exit_unresolved(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            write(root, "x.cc", """namespace ns {
void f() {
  {
    auto silent = [&](int b) { return b; };
    silent(1);
  }
  silent(2);                                 // M05: after block, no global
}
}
""")
            database = Path(td) / "g.db"
            full_index(root, database)
            with closing(sqlite3.connect(database)) as con:
                row = con.execute(
                    "SELECT status, resolution_strategy FROM raw_references "
                    "WHERE reference_type='CALLS' AND start_line=7").fetchone()
            self.assertEqual(row[0], "unresolved")


@unittest.skipUnless(HAS_CPP_GRAMMARS, "tree-sitter-c and tree-sitter-cpp are required")
class LambdaVersionAndIncrementalTests(unittest.TestCase):
    """I01/I02: version gate forces reparse; incremental == full parity."""

    def test_version_constants(self) -> None:
        from provenlattice.graph import PARSER_FACTS_VERSION
        self.assertEqual(CALL_KIND_VERSION, 10)
        self.assertEqual(PARSER_FACTS_VERSION, 10)

    def test_incremental_parity_with_lambda_edit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            write(root, "src/t.cc", """namespace ns {
void f() {
  auto g = [&](int b) { return b; };
  g(1);
}
int h() { return 0; }
}
""")
            full_db = Path(td) / "full.db"
            full_index(root, full_db)
            inc_db = Path(td) / "inc.db"
            full_index(root, inc_db)
            # Edit: add a second lambda with a different name and a call.
            write(root, "src/t.cc", """namespace ns {
void f() {
  auto g = [&](int b) { return b; };
  g(1);
  auto k = [&](int b) { return b + 1; };
  k(2);
}
int h() { return 0; }
}
""")
            full_index(root, full_db)
            incremental_update(root, inc_db)
            with closing(sqlite3.connect(full_db)) as a, closing(sqlite3.connect(inc_db)) as b:
                a.row_factory = b.row_factory = sqlite3.Row
                fa = sorted(tuple(r) for r in a.execute(
                    "SELECT status, resolution_strategy, resolved_symbol_id FROM raw_references "
                    "WHERE reference_type='CALLS'"))
                fb = sorted(tuple(r) for r in b.execute(
                    "SELECT status, resolution_strategy, resolved_symbol_id FROM raw_references "
                    "WHERE reference_type='CALLS'"))
                self.assertEqual(fa, fb)

    def test_old_version_gate_forces_reparse(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "repo"
            write(root, "src/t.cc", """namespace ns {
void f() {
  auto g = [&](int b) { return b; };
  g(1);
}
}
""")
            database = Path(td) / "g.db"
            full_index(root, database)
            # Downgrade the stored parser-facts/call-kind stamps (they live
            # in the File node metadata) to the old baseline (pf8/ck7) and
            # verify the freshness gate reports the mismatch instead of
            # silently reusing stale facts.
            with closing(sqlite3.connect(database)) as con:
                for row in con.execute("SELECT id, metadata FROM nodes WHERE kind='File'"):
                    meta = json.loads(row[1])
                    parsed = meta.setdefault("parsed", {})
                    parsed["parser_facts_version"] = 8
                    parsed["call_kind_version"] = 7
                    con.execute("UPDATE nodes SET metadata=? WHERE id=?",
                                (json.dumps(meta), row[0]))
                con.commit()
            from provenlattice.graph import graph_freshness
            report = graph_freshness(database)
            self.assertEqual(report["fresh"], False)
            self.assertIn("parser_facts_version_mismatch", report["reasons"])
            self.assertIn("call_kind_version_mismatch", report["reasons"])


@unittest.skipUnless(HAS_CPP_GRAMMARS, "tree-sitter-c and tree-sitter-cpp are required")
class LambdaC6FoldTests(unittest.TestCase):
    """C6: a lambda whose body contains a most-vexing-parse declaration must
    not produce a Function pseudo-symbol at the lambda line."""

    def test_lambda_with_vexing_body_emits_only_symbol(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "vex.cc"
            path.write_text("""namespace ns {
struct X { X(int); };
void f() {
  auto verify = [&](int index) {
    X iterator_guard(iterator);
    return index;
  };
  verify(1);
}
}
""", encoding="utf-8")
            parsed = CppTreeSitterParser("cpp").parse(path, "vex.cc")
            kinds = {s.name: s.kind for s in parsed.symbols}
            self.assertEqual(kinds.get("verify"), "Symbol")
            self.assertNotEqual(kinds.get("verify"), "Function")


if __name__ == "__main__":
    unittest.main()
