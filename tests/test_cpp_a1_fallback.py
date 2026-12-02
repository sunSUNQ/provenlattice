# A1 (issue-pilot #166): M2 preprocessor-stripping fallback tests.
from __future__ import annotations

import unittest
from pathlib import Path

from provenlattice.parsing.cpp import (
    A1_FALLBACK_ERROR_THRESHOLD, CppExtractor, CppTreeSitterParser,
    _a1_merge_parsed, _a1_strip_directives, tree_sitter_c, tree_sitter_cpp,
)
from provenlattice.models import ParsedFile, ParsedReference, ParsedSymbol

HAS_CPP_GRAMMARS = tree_sitter_c is not None and tree_sitter_cpp is not None

FIXTURE = Path(__file__).parent / "fixture_cpp" / "a1" / "a1_swallowed.cpp"


@unittest.skipUnless(HAS_CPP_GRAMMARS, "tree-sitter-c and tree-sitter-cpp are required")
class A1FallbackTests(unittest.TestCase):
    def test_threshold_is_frozen_module_constant(self) -> None:
        self.assertIsInstance(A1_FALLBACK_ERROR_THRESHOLD, int)
        self.assertEqual(A1_FALLBACK_ERROR_THRESHOLD, 10)

    def test_primary_parse_swallows_member_definition(self) -> None:
        parser = CppTreeSitterParser("cpp")
        tree = parser._parser.parse(FIXTURE.read_bytes())
        primary = CppExtractor(FIXTURE.read_bytes(), "a1_swallowed.cpp", "cpp").extract(tree.root_node)
        self.assertFalse(any(s.name == "openFile" for s in primary.symbols),
                         "openFile must be swallowed in the primary parse")

    def test_fallback_recovers_symbol_and_owner(self) -> None:
        parsed = CppTreeSitterParser("cpp").parse(FIXTURE, "a1_swallowed.cpp")
        recovered = [s for s in parsed.symbols if s.metadata.get("a1_recovered")]
        openfile = next((s for s in recovered if s.name == "openFile"), None)
        self.assertIsNotNone(openfile, "openFile must be recovered by the fallback")
        self.assertEqual(openfile.kind, "Method")
        calls = [r for r in parsed.references
                 if r.type == "CALLS" and r.source_qualified_name == openfile.qualified_name]
        self.assertTrue(any(r.target == "openExistingFile" for r in calls))
        self.assertTrue(any(r.target == "initAndOpenFile" for r in calls))

    def test_fallback_failure_keeps_primary(self) -> None:
        import provenlattice.parsing.cpp as cpp_mod
        original = cpp_mod._a1_strip_directives

        def boom(source):
            raise RuntimeError("simulated fallback failure")

        cpp_mod._a1_strip_directives = boom
        try:
            parsed = CppTreeSitterParser("cpp").parse(FIXTURE, "a1_swallowed.cpp")
        finally:
            cpp_mod._a1_strip_directives = original
        self.assertFalse(any(s.name == "openFile" for s in parsed.symbols),
                         "primary preserved on fallback failure")

    def test_no_breakage_file_has_no_recovered_symbols(self) -> None:
        parsed = CppTreeSitterParser("cpp").parse(
            Path(__file__).parent / "fixture_cpp" / "src" / "main.cpp", "src/main.cpp")
        self.assertFalse(any(s.metadata.get("a1_recovered") for s in parsed.symbols))

    def test_merge_is_additive_and_dedupes(self) -> None:
        primary = ParsedFile(
            [ParsedSymbol("Function", "keep", "keep", 1, 1, "()", True, {})],
            [ParsedReference("keep", "CALLS", "t", start_line=1)],
            [],
        )
        stripped = ParsedFile(
            [
                ParsedSymbol("Function", "keep", "keep", 5, 5, "()", True, {}),
                ParsedSymbol("Function", "rec", "rec", 6, 6, "()", True, {}),
                ParsedSymbol("Function", "rec", "rec", 7, 7, "()", True, {}),
            ],
            [
                ParsedReference("rec", "CALLS", "callee", start_line=6),
                ParsedReference("keep", "CALLS", "t", start_line=1),
            ],
            [],
        )
        merged = _a1_merge_parsed(primary, stripped)
        names = [(s.qualified_name, s.start_line) for s in merged.symbols]
        self.assertEqual(names, [("keep", 1), ("rec", 6)])
        rec = next(s for s in merged.symbols if s.qualified_name == "rec")
        self.assertTrue(rec.metadata["a1_recovered"])
        self.assertEqual(len(rec.metadata.get("duplicate_sites", [])), 1)
        refs = [(r.source_qualified_name, r.target, r.start_line) for r in merged.references]
        self.assertEqual(refs, [("keep", "t", 1), ("rec", "callee", 6)])

    def test_strip_directives_keeps_branch_text(self) -> None:
        source = b"#ifdef X\nint a;\n#else\nint b;\n#endif\nint c;\n"
        stripped = _a1_strip_directives(source)
        self.assertNotIn(b"#", stripped)
        self.assertIn(b"int a;", stripped)
        self.assertIn(b"int b;", stripped)
        self.assertIn(b"int c;", stripped)


if __name__ == "__main__":
    unittest.main()
