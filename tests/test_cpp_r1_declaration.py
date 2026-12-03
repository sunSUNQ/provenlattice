# R1 (issue-pilot #167): declaration-branch pseudo-symbol and initializer
# ownership tests.
from __future__ import annotations

import unittest
from pathlib import Path

from provenlattice.parsing.cpp import CppTreeSitterParser, tree_sitter_c, tree_sitter_cpp

HAS_CPP_GRAMMARS = tree_sitter_c is not None and tree_sitter_cpp is not None

FIXTURE = Path(__file__).parent / "fixture_cpp" / "r1" / "r1_decl.cpp"


@unittest.skipUnless(HAS_CPP_GRAMMARS, "tree-sitter-c and tree-sitter-cpp are required")
class R1DeclarationTests(unittest.TestCase):
    def _parse(self):
        return CppTreeSitterParser("cpp").parse(FIXTURE, "r1_decl.cpp")

    def test_variable_declarations_emit_no_function_symbols(self) -> None:
        parsed = self._parse()
        names = {s.name for s in parsed.symbols if s.kind in ("Function", "Method")}
        self.assertNotIn("rc", names)
        self.assertNotIn("local", names)
        self.assertNotIn("fp", names)

    def test_function_prototype_keeps_symbol(self) -> None:
        parsed = self._parse()
        methods = [s for s in parsed.symbols if s.kind == "Method" and s.name == "run"]
        self.assertTrue(methods, "prototype `int run(int)` must keep its Method symbol")

    def test_file_scope_initializer_call_is_file_owned(self) -> None:
        parsed = self._parse()
        # rc's initializer call runs at file scope: owner must NOT be a
        # function-qualified name (File-owned semantics, A2 contract).
        rc_calls = [r for r in parsed.references
                    if r.type == "CALLS" and r.target == "helper"
                    and r.source_qualified_name != "Worker.run"]
        self.assertTrue(rc_calls)
        for r in rc_calls:
            self.assertEqual(r.source_qualified_name, "")

    def test_in_function_initializer_call_owned_by_enclosing(self) -> None:
        parsed = self._parse()
        run_calls = [r for r in parsed.references
                     if r.type == "CALLS" and r.source_qualified_name == "Worker.run"]
        # the `local` initializer call is walked while Worker.run's scope is
        # active (R1: no pop before the walk)
        self.assertTrue(any(r.target == "helper" for r in run_calls))
        self.assertTrue(any(r.target == "fp" for r in run_calls))

    def test_plain_declaration_without_initializer_emits_nothing(self) -> None:
        # The fixture has no bare `int x;` — synthesize via a temp file to keep
        # the fixture minimal.
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "bare.cpp"
            p.write_text("int plain;\nint helper() { return 0; }\n", encoding="utf-8")
            parsed = CppTreeSitterParser("cpp").parse(p, "bare.cpp")
            names = {s.name for s in parsed.symbols if s.kind in ("Function", "Method")}
            self.assertNotIn("plain", names)
            self.assertIn("helper", names)


if __name__ == "__main__":
    unittest.main()
