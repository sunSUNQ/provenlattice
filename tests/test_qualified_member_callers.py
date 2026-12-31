"""Issue-pilot #218: qualified / member calls with same-named short symbols.

Fixture A: `a::run(1)` / `b::run(2)` with `a::run` and `b::run` both present.
Fixture B: `a.run(1)` / `b.run(2)` on parameters typed `A&` / `B&`, with
`A::run` and `B::run` both present.

The qualified prefix (call_shape=qualified) or the receiver type
(receiver_type fact from the parser) must select the one matching target;
otherwise the existing fail-closed ambiguity stays.
"""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from provenlattice.graph import full_index
from provenlattice.query import GraphQuery

NAMESPACE_FIXTURE = (
    "namespace a { int run(int x) { return x; } }\n"
    "namespace b { int run(int x) { return x; } }\n"
    "void use_a(void) { a::run(1); }\n"
    "void use_b(void) { b::run(2); }\n"
)

MEMBER_FIXTURE = (
    "struct A { int run(int x); };\n"
    "struct B { int run(int x); };\n"
    "int A::run(int x) { return x; }\n"
    "int B::run(int x) { return x; }\n"
    "void use_a(A &a) { a.run(1); }\n"
    "void use_b(B &b) { b.run(2); }\n"
)

ARROW_FIXTURE = (
    "struct A { int run(int x); };\n"
    "struct B { int run(int x); };\n"
    "int A::run(int x) { return x; }\n"
    "int B::run(int x) { return x; }\n"
    "void use_a(A *a) { a->run(1); }\n"
    "void use_b(B *b) { b->run(2); }\n"
)

AMBIGUOUS_FIXTURE = (
    "struct A { int run(int x); };\n"
    "struct B { int run(int x); };\n"
    "int A::run(int x) { return x; }\n"
    "int B::run(int x) { return x; }\n"
    "struct C { int other(int x); };\n"
    "int C::other(int x) { return x; }\n"
    "void use_c(C &c) { c.run(1); }\n"
)

OVERLOAD_FIXTURE = (
    "struct A { int run(int x); int run(double x); };\n"
    "int A::run(int x) { return x; }\n"
    "int A::run(double x) { return 0; }\n"
    "void use_a(A &a) { a.run(1); }\n"
)

NESTED_NAMESPACE_FIXTURE = (
    "namespace a { int run(int x) { return x; } }\n"
    "namespace b {\n"
    "namespace a { int run(int x) { return x; } }\n"
    "void use_b(void) { a::run(1); }\n"
    "}\n"
)

INNER_ONLY_NAMESPACE_FIXTURE = (
    "namespace b {\n"
    "namespace a { int run(int x) { return x; } }\n"
    "void use_b(void) { a::run(1); }\n"
    "}\n"
)

NESTED_TYPE_FIXTURE = (
    "struct S { int run(int x); };\n"
    "int S::run(int x) { return x; }\n"
    "namespace n1 {\n"
    "struct S { int run(int x); };\n"
    "int S::run(int x) { return x; }\n"
    "void use_inner(void) { S s; s.run(1); }\n"
    "}\n"
)

INNER_ONLY_TYPE_FIXTURE = (
    "namespace n1 {\n"
    "struct S { int run(int x); };\n"
    "int S::run(int x) { return x; }\n"
    "void use_inner(void) { S s; s.run(1); }\n"
    "}\n"
)

LAMBDA_SHADOW_FIXTURE = (
    "struct A { int run(int x); };\n"
    "struct B { int run(int x); };\n"
    "int A::run(int x) { return x; }\n"
    "int B::run(int x) { return x; }\n"
    "void f(A &a) { auto l = [](B &a) { a.run(1); }; }\n"
)

BLOCK_SHADOW_FIXTURE = (
    "struct A { int run(int x); };\n"
    "struct B { int run(int x); };\n"
    "int A::run(int x) { return x; }\n"
    "int B::run(int x) { return x; }\n"
    "void g(A &a) { { auto a = B{}; a.run(1); } }\n"
)


class QualifiedMemberCallersTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "repo"
        self.database = Path(self.temp.name) / "graph.db"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def build(self, files: dict[str, str]) -> None:
        for relative, value in files.items():
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(value.encode("utf-8"))
        full_index(self.root, self.database)

    def node_id(self, qualified_name: str, kind: str) -> str:
        with closing(sqlite3.connect(self.database)) as connection:
            rows = [row[0] for row in connection.execute(
                "SELECT id FROM nodes WHERE kind=? AND qualified_name=?",
                (kind, qualified_name))]
        self.assertEqual(len(rows), 1, (qualified_name, rows))
        return rows[0]

    def references(self, raw_name: str) -> list[dict]:
        with closing(sqlite3.connect(self.database)) as connection:
            connection.row_factory = sqlite3.Row
            return [dict(row) for row in connection.execute(
                "SELECT raw_name, start_line, status, resolved_symbol_id, "
                "resolution_strategy, candidate_symbols FROM raw_references "
                "WHERE reference_type='CALLS' AND raw_name=? ORDER BY start_line",
                (raw_name,))]

    def calls_edges(self) -> set[tuple[str, str]]:
        with closing(sqlite3.connect(self.database)) as connection:
            return set(connection.execute(
                "SELECT src_id, dst_id FROM edges WHERE type='CALLS'"))

    def callers(self, symbol_id: str, **kwargs) -> list[str]:
        with GraphQuery(self.database) as query:
            result = query.get_callers(symbol_id, **kwargs)
        return [item["qualified_name"] for item in result["data"]]

    # ---- fixture A: namespace-qualified call ---------------------------------
    def test_namespace_qualified_calls_resolve_to_their_prefix(self) -> None:
        self.build({"src/ns.cpp": NAMESPACE_FIXTURE})
        a_run = self.node_id("a.run", "Function")
        b_run = self.node_id("b.run", "Function")
        a_refs = self.references("a.run")
        b_refs = self.references("b.run")
        self.assertEqual(len(a_refs), 1)
        self.assertEqual(len(b_refs), 1)
        self.assertEqual(a_refs[0]["status"], "resolved")
        self.assertEqual(a_refs[0]["resolved_symbol_id"], a_run)
        self.assertEqual(a_refs[0]["resolution_strategy"],
                         "qualified_name_resolution")
        self.assertEqual(b_refs[0]["status"], "resolved")
        self.assertEqual(b_refs[0]["resolved_symbol_id"], b_run)
        edges = self.calls_edges()
        use_a = self.node_id("use_a", "Function")
        use_b = self.node_id("use_b", "Function")
        self.assertIn((use_a, a_run), edges)
        self.assertIn((use_b, b_run), edges)
        self.assertNotIn((use_a, b_run), edges)
        self.assertNotIn((use_b, a_run), edges)
        self.assertEqual(self.callers(a_run), ["use_a"])
        self.assertEqual(self.callers(b_run), ["use_b"])

    # ---- fixture B: member call with receiver type ---------------------------
    def test_class_member_calls_resolve_via_receiver_type(self) -> None:
        self.build({"src/mem.cpp": MEMBER_FIXTURE})
        a_run = self.node_id("A.run", "Method")
        b_run = self.node_id("B.run", "Method")
        a_refs = self.references("a.run")
        b_refs = self.references("b.run")
        self.assertEqual(len(a_refs), 1, a_refs)
        self.assertEqual(len(b_refs), 1, b_refs)
        self.assertEqual(a_refs[0]["status"], "resolved", a_refs)
        self.assertEqual(a_refs[0]["resolved_symbol_id"], a_run)
        self.assertEqual(a_refs[0]["resolution_strategy"],
                         "qualified_name_resolution")
        self.assertEqual(b_refs[0]["status"], "resolved", b_refs)
        self.assertEqual(b_refs[0]["resolved_symbol_id"], b_run)
        edges = self.calls_edges()
        use_a = self.node_id("use_a", "Function")
        use_b = self.node_id("use_b", "Function")
        self.assertIn((use_a, a_run), edges)
        self.assertIn((use_b, b_run), edges)
        self.assertNotIn((use_a, b_run), edges)
        self.assertNotIn((use_b, a_run), edges)
        self.assertEqual(self.callers(a_run), ["use_a"])
        self.assertEqual(self.callers(b_run), ["use_b"])

    def test_arrow_member_calls_resolve_via_receiver_type(self) -> None:
        self.build({"src/arrow.cpp": ARROW_FIXTURE})
        a_run = self.node_id("A.run", "Method")
        b_run = self.node_id("B.run", "Method")
        self.assertEqual(self.callers(a_run), ["use_a"])
        self.assertEqual(self.callers(b_run), ["use_b"])

    def test_local_receiver_and_namespaced_receiver_type_resolve(self) -> None:
        fixture = (
            "namespace demo { struct S { int run(int x); }; "
            "int S::run(int x) { return x; } }\n"
            "void use_ns(void) { demo::S s; s.run(1); }\n"
            "struct A { int run(int x); };\n"
            "int A::run(int x) { return x; }\n"
            "void use_local(void) { A a; a.run(2); }\n"
        )
        self.build({"src/local.cpp": fixture})
        ns_run = self.node_id("demo.S.run", "Method")
        a_run = self.node_id("A.run", "Method")
        self.assertEqual(self.callers(ns_run), ["use_ns"])
        self.assertEqual(self.callers(a_run), ["use_local"])

    # ---- fail-closed shapes --------------------------------------------------
    def test_member_call_with_unrelated_receiver_type_stays_ambiguous(self) -> None:
        self.build({"src/amb.cpp": AMBIGUOUS_FIXTURE})
        refs = self.references("c.run")
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0]["status"], "ambiguous")
        self.assertIsNone(refs[0]["resolved_symbol_id"])
        self.assertEqual(self.calls_edges(), set())

    def test_member_call_with_overload_stays_ambiguous(self) -> None:
        self.build({"src/ov.cpp": OVERLOAD_FIXTURE})
        refs = self.references("a.run")
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0]["status"], "ambiguous")
        self.assertIsNone(refs[0]["resolved_symbol_id"])
        self.assertEqual(self.calls_edges(), set())

    # ---- scope-aware fail-closed (review of PR #196) -----------------------
    def test_nested_namespace_qualified_call_stays_ambiguous(self) -> None:
        self.build({"src/nested_ns.cpp": NESTED_NAMESPACE_FIXTURE})
        refs = self.references("a.run")
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0]["status"], "ambiguous")
        self.assertIsNone(refs[0]["resolved_symbol_id"])
        self.assertEqual(self.calls_edges(), set())

    def test_nested_namespace_resolves_inner_target_when_only_one_exists(self) -> None:
        self.build({"src/inner_ns.cpp": INNER_ONLY_NAMESPACE_FIXTURE})
        inner = self.node_id("b.a.run", "Function")
        refs = self.references("a.run")
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0]["status"], "resolved")
        self.assertEqual(refs[0]["resolved_symbol_id"], inner)
        self.assertIn(inner, {dst for _src, dst in self.calls_edges()})

    def test_namespaced_short_type_member_call_stays_ambiguous(self) -> None:
        self.build({"src/nested_type.cpp": NESTED_TYPE_FIXTURE})
        refs = self.references("s.run")
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0]["status"], "ambiguous")
        self.assertIsNone(refs[0]["resolved_symbol_id"])
        self.assertEqual(self.calls_edges(), set())

    def test_namespaced_type_resolves_when_only_inner_target_exists(self) -> None:
        self.build({"src/inner_only.cpp": INNER_ONLY_TYPE_FIXTURE})
        inner = self.node_id("n1.S.run", "Method")
        refs = self.references("s.run")
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0]["status"], "resolved")
        self.assertEqual(refs[0]["resolved_symbol_id"], inner)
        self.assertIn(inner, {dst for _src, dst in self.calls_edges()})

    def test_lambda_parameter_shadows_outer_receiver_type(self) -> None:
        self.build({"src/lambda_shadow.cpp": LAMBDA_SHADOW_FIXTURE})
        b_run = self.node_id("B.run", "Method")
        refs = self.references("a.run")
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0]["status"], "resolved")
        self.assertEqual(refs[0]["resolved_symbol_id"], b_run)
        self.assertEqual(self.calls_edges(), {
            (self.node_id("f", "Function"), b_run)})

    def test_block_unknown_type_shadows_outer_receiver_type(self) -> None:
        self.build({"src/block_shadow.cpp": BLOCK_SHADOW_FIXTURE})
        refs = self.references("a.run")
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0]["status"], "ambiguous")
        self.assertIsNone(refs[0]["resolved_symbol_id"])
        self.assertEqual(self.calls_edges(), set())

    # ---- control-statement receiver-type scopes (review round 2) -----------
    def receiver_refs(self) -> list[dict]:
        with closing(sqlite3.connect(self.database)) as connection:
            connection.row_factory = sqlite3.Row
            return [dict(row) for row in connection.execute(
                "SELECT raw_name, start_line, status, resolved_symbol_id, "
                "resolution_strategy, candidate_symbols FROM raw_references "
                "WHERE reference_type='CALLS' AND raw_name IN ('a.run', 'a->run') "
                "ORDER BY start_line")]

    def assert_receiver_scoped(self, fixture: str) -> None:
        """Line 5 sees the statement-local receiver; line 6 the outer one."""
        self.build({"src/scope.cpp": fixture})
        a_run = self.node_id("A.run", "Method")
        b_run = self.node_id("B.run", "Method")
        refs = self.receiver_refs()
        self.assertEqual(len(refs), 2, refs)
        self.assertEqual(refs[0]["start_line"], 5, refs)
        self.assertEqual(refs[0]["status"], "resolved", refs[0])
        self.assertEqual(refs[0]["resolved_symbol_id"], b_run)
        self.assertEqual(refs[1]["start_line"], 6, refs)
        self.assertEqual(refs[1]["status"], "resolved", refs[1])
        self.assertEqual(refs[1]["resolved_symbol_id"], a_run)
        f = self.node_id("f", "Function")
        edges = self.calls_edges()
        self.assertIn((f, b_run), edges)
        self.assertIn((f, a_run), edges)

    def test_range_for_variable_shadows_outer_receiver(self) -> None:
        self.assert_receiver_scoped(
            "struct A { int run(int x); }; int A::run(int x) { return x; }\n"
            "struct B { int run(int x); }; int B::run(int x) { return x; }\n"
            "struct List { B *begin(); B *end(); };\n"
            "void f(A &a, List &l) {\n"
            "  for (B &a : l) { a.run(1); }\n"
            "  a.run(2);\n"
            "}\n")

    def test_if_init_declaration_does_not_leak_past_the_if(self) -> None:
        self.assert_receiver_scoped(
            "struct A { int run(int x); }; int A::run(int x) { return x; }\n"
            "struct B { int run(int x); }; int B::run(int x) { return x; }\n"
            "B *get(void);\n"
            "void f(A &a, bool c) {\n"
            "  if (B *a = get()) { a->run(1); }\n"
            "  a.run(2);\n"
            "}\n")

    def test_for_init_declaration_does_not_leak_past_the_loop(self) -> None:
        self.assert_receiver_scoped(
            "struct A { int run(int x); }; int A::run(int x) { return x; }\n"
            "struct B { int run(int x); }; int B::run(int x) { return x; }\n"
            "B *get(void);\n"
            "void f(A &a, bool c) {\n"
            "  for (B *a = get(); c; ) { a->run(1); }\n"
            "  a.run(2);\n"
            "}\n")

    def test_while_condition_declaration_does_not_leak_past_the_loop(self) -> None:
        self.assert_receiver_scoped(
            "struct A { int run(int x); }; int A::run(int x) { return x; }\n"
            "struct B { int run(int x); }; int B::run(int x) { return x; }\n"
            "B *get(void);\n"
            "void f(A &a, bool c) {\n"
            "  while (B *a = get()) { a->run(1); }\n"
            "  a.run(2);\n"
            "}\n")

    def test_switch_condition_declaration_does_not_leak_past_the_switch(self) -> None:
        self.assert_receiver_scoped(
            "struct A { int run(int x); }; int A::run(int x) { return x; }\n"
            "struct B { int run(int x); }; int B::run(int x) { return x; }\n"
            "B *get(void);\n"
            "void f(A &a, int c) {\n"
            "  switch (B *a = get()) { default: a->run(1); }\n"
            "  a.run(2);\n"
            "}\n")

    def test_unknown_range_for_type_shadows_outer_receiver(self) -> None:
        self.build({"src/unknown_range.cpp": (
            "struct A { int run(int x); }; int A::run(int x) { return x; }\n"
            "struct B { int run(int x); }; int B::run(int x) { return x; }\n"
            "struct List { B *begin(); B *end(); };\n"
            "void f(A &a, List &l) {\n"
            "  for (auto &a : l) { a.run(1); }\n"
            "}\n")})
        refs = self.references("a.run")
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0]["status"], "ambiguous")
        self.assertIsNone(refs[0]["resolved_symbol_id"])
        self.assertEqual(self.calls_edges(), set())

    def test_unknown_if_init_type_shadows_only_inside_the_if(self) -> None:
        self.build({"src/unknown_if.cpp": (
            "struct A { int run(int x); }; int A::run(int x) { return x; }\n"
            "struct B { int run(int x); }; int B::run(int x) { return x; }\n"
            "B *get(void);\n"
            "void f(A &a, bool c) {\n"
            "  if (auto *a = get()) { a->run(1); }\n"
            "  a.run(2);\n"
            "}\n")})
        a_run = self.node_id("A.run", "Method")
        refs = self.receiver_refs()
        self.assertEqual(len(refs), 2, refs)
        self.assertEqual(refs[0]["start_line"], 5, refs)
        self.assertEqual(refs[0]["status"], "unresolved", refs[0])
        self.assertIsNone(refs[0]["resolved_symbol_id"])
        self.assertEqual(refs[1]["start_line"], 6, refs)
        self.assertEqual(refs[1]["status"], "resolved", refs[1])
        self.assertEqual(refs[1]["resolved_symbol_id"], a_run)
        self.assertEqual(self.callers(a_run), ["f"])


class QualifiedCallTestBoundaryTests(unittest.TestCase):
    """#215 × #218: a qualified target that lives only in test code is never
    bound from production source; it stays ambiguous evidence."""

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "repo"
        self.database = Path(self.temp.name) / "graph.db"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def build(self, files: dict[str, str]) -> None:
        for relative, value in files.items():
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(value.encode("utf-8"))
        full_index(self.root, self.database)

    def node_id(self, qualified_name: str, kind: str) -> str:
        with closing(sqlite3.connect(self.database)) as connection:
            rows = [row[0] for row in connection.execute(
                "SELECT id FROM nodes WHERE kind=? AND qualified_name=?",
                (kind, qualified_name))]
        self.assertEqual(len(rows), 1, (qualified_name, rows))
        return rows[0]

    def references(self, raw_name: str) -> list[dict]:
        with closing(sqlite3.connect(self.database)) as connection:
            connection.row_factory = sqlite3.Row
            return [dict(row) for row in connection.execute(
                "SELECT raw_name, start_line, status, resolved_symbol_id, "
                "resolution_strategy, candidate_symbols FROM raw_references "
                "WHERE reference_type='CALLS' AND raw_name=? ORDER BY start_line",
                (raw_name,))]

    def calls_edges(self) -> set[tuple[str, str]]:
        with closing(sqlite3.connect(self.database)) as connection:
            return set(connection.execute(
                "SELECT src_id, dst_id FROM edges WHERE type='CALLS'"))

    def test_qualified_target_only_in_test_code_stays_ambiguous(self) -> None:
        self.build({
            "src/use.cpp": "void use_a(void) { a::run(1); }\n",
            "tests/test_impl.cpp": (
                "namespace a { int run(int x) { return x; } }\n"),
        })
        refs = self.references("a.run")
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0]["status"], "ambiguous")
        self.assertIsNone(refs[0]["resolved_symbol_id"])
        self.assertEqual(refs[0]["resolution_strategy"],
                         "test_candidates_only")
        candidate_ids = json.loads(refs[0]["candidate_symbols"])
        self.assertEqual(len(candidate_ids), 1)
        test_run = self.node_id("a.run", "Function")
        self.assertEqual(candidate_ids, [test_run])
        self.assertEqual(self.calls_edges(), set())


if __name__ == "__main__":
    unittest.main()
