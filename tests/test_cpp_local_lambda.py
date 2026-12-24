# Local lambda callable identity (issue #225): same-scope direct CALLS
# binding, scope isolation, global shadowing priority, and no-guessing.
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from provenlattice.graph import full_index
from provenlattice.parsing.cpp import (
    CppTreeSitterParser,
    tree_sitter_c,
    tree_sitter_cpp,
)

HAS_CPP_GRAMMARS = tree_sitter_c is not None and tree_sitter_cpp is not None

# L01-L13 lambda callable-identity cases from the REG-003 analysis: same-
# scope direct calls bind the local lambda identity; other functions never
# bind it (scope isolation); a local lambda shadows a same-named global;
# shadowing inside one function stays ambiguous; ordinary variables and
# function pointers still produce no Function/Method symbol.
FIXTURE = """namespace ns {

int testCase(int x) { return x; }          // L09: global same-name

void f() {
  // L03: local lambda directly initialized with a lambda expression.
  auto testCase = [&](int b) { return b; }; // L03 identity
  // L04/L05: same-scope direct calls bind the local lambda.
  testCase(1);                              // L04
  testCase(2);                              // L05
}

void g() {
  // L06: a call from another function must NOT bind f's lambda; it binds
  // the global same-name function instead.
  testCase(4);                              // L06
}

void h() {
  // L07: same-name lambda in a different function stays isolated.
  auto testCase = [&](int b) { return b + 2; };
  testCase(5);                              // L07
}

void s() {
  // L10: nested shadowing with the same name -> ambiguous, never guessed.
  auto testCase = [&](int b) { return b; };
  {
    auto testCase = [&](int b) { return b + 1; };
    testCase(6);                            // L10a
  }
  testCase(7);                              // L10b
}

// L01/L02/L12: ordinary variables and function pointers still produce no
// Function/Method symbol and no callable identity.
void k() {
  int plain = 1;
  auto plain_auto = 2;
  int (*fp)(int) = testCase;
  fp(8);                                    // L12: unresolved (no identity)
}
}
"""


@unittest.skipUnless(HAS_CPP_GRAMMARS, "tree-sitter-c and tree-sitter-cpp are required")
class LocalLambdaCallableIdentityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "repo"
        (self.root / "src").mkdir(parents=True)
        (self.root / "src" / "local_lambda.cpp").write_text(FIXTURE, encoding="utf-8")
        self.database = Path(self.temp.name) / "graph.db"
        full_index(self.root, self.database)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def call(self, raw_name: str, start_line: int) -> dict:
        with closing(sqlite3.connect(self.database)) as con:
            con.row_factory = sqlite3.Row
            row = con.execute(
                "SELECT rr.* FROM raw_references rr JOIN files f ON f.file_id=rr.file_id "
                "WHERE rr.reference_type='CALLS' AND rr.raw_name=? AND rr.start_line=? "
                "ORDER BY rr.start_line LIMIT 1",
                (raw_name, start_line),
            ).fetchone()
            self.assertIsNotNone(row, f"no CALLS row for {raw_name}@{start_line}")
            resolved = None
            if row["resolved_symbol_id"]:
                resolved = con.execute(
                    "SELECT qualified_name FROM nodes WHERE id=?",
                    (row["resolved_symbol_id"],),
                ).fetchone()
            result = dict(row)
            result["resolved_qualified_name"] = resolved["qualified_name"] if resolved else None
            return result

    def test_l03_lambda_identity_is_emitted(self) -> None:
        with closing(sqlite3.connect(self.database)) as con:
            rows = con.execute(
                "SELECT qualified_name, metadata FROM nodes WHERE kind='Symbol' "
                "AND name='testCase' ORDER BY start_line"
            ).fetchall()
        self.assertEqual(
            [r[0] for r in rows],
            ["ns.f.testCase", "ns.h.testCase", "ns.s.testCase", "ns.s.testCase"],
        )
        self.assertTrue(all('"local_lambda"' in r[1] for r in rows))

    def test_l04_l05_same_scope_calls_bind_the_local_lambda(self) -> None:
        for line, expected in ((9, "ns.f.testCase"), (10, "ns.f.testCase")):
            with self.subTest(line=line):
                row = self.call("testCase", line)
                self.assertEqual(row["status"], "resolved")
                self.assertEqual(row["resolved_qualified_name"], expected)
                self.assertEqual(row["resolution_strategy"], "local_lambda_resolution")

    def test_l06_other_function_binds_global_not_local_lambda(self) -> None:
        # g has no local lambda: the call must fall through to the global
        # same-name function, never to f's lambda.
        row = self.call("testCase", 16)
        self.assertEqual(row["status"], "resolved")
        self.assertEqual(row["resolved_qualified_name"], "ns.testCase")
        self.assertEqual(row["resolution_strategy"], "same_file_resolution")

    def test_l07_same_name_lambda_in_another_function_stays_isolated(self) -> None:
        row = self.call("testCase", 22)
        self.assertEqual(row["status"], "resolved")
        self.assertEqual(row["resolved_qualified_name"], "ns.h.testCase")
        self.assertEqual(row["resolution_strategy"], "local_lambda_resolution")

    def test_l09_local_lambda_shadows_global_same_name(self) -> None:
        # f declares a local lambda named testCase while a global testCase
        # exists in the same file: same-scope calls bind the local lambda.
        row = self.call("testCase", 9)
        self.assertEqual(row["resolved_qualified_name"], "ns.f.testCase")

    def test_l10_shadowing_inside_one_function(self) -> None:
        # Issue #227 lexical-range semantics: inside the inner block both
        # same-name lambdas are visible -> ambiguous, never guessed; after
        # the inner block exits, only the outer lambda is in range -> it
        # resolves (L08 outer-call expectation from the frozen matrix).
        row = self.call("testCase", 30)
        self.assertEqual(row["status"], "ambiguous")
        self.assertIsNone(row["resolved_symbol_id"])
        row = self.call("testCase", 32)
        self.assertEqual(row["status"], "resolved")
        self.assertEqual(row["resolved_qualified_name"], "ns.s.testCase")
        with closing(sqlite3.connect(self.database)) as con:
            start_line = con.execute(
                "SELECT start_line FROM nodes WHERE id=?",
                (row["resolved_symbol_id"],),
            ).fetchone()[0]
        self.assertEqual(start_line, 27)  # the OUTER lambda, not the inner one

    def test_l01_l02_l12_ordinary_variables_and_fp_get_no_identity(self) -> None:
        with closing(sqlite3.connect(self.database)) as con:
            names = {
                r[0] for r in con.execute(
                    "SELECT name FROM nodes WHERE kind IN ('Function','Method')")
            }
            self.assertNotIn("plain", names)
            self.assertNotIn("plain_auto", names)
            self.assertNotIn("fp", names)
        row = self.call("fp", 41)
        self.assertEqual(row["status"], "unresolved")
        self.assertIsNone(row["resolved_symbol_id"])

    def test_calls_edges_exist_for_local_lambda_binding(self) -> None:
        with closing(sqlite3.connect(self.database)) as con:
            rows = con.execute(
                "SELECT e.metadata FROM edges e "
                "WHERE e.type='CALLS' AND e.dst_id IN "
                "(SELECT id FROM nodes WHERE kind='Symbol')"
            ).fetchall()
        self.assertEqual(len(rows), 3)  # f->f.testCase, h->h.testCase, s->s.testCase outer (edge id dedupes per src/dst pair)
        self.assertTrue(all('"resolution": "local_lambda_resolution"' in r[0] for r in rows))


if __name__ == "__main__":
    unittest.main()
