# A1 (issue-pilot #166): M2 preprocessor-stripping fallback tests.
from __future__ import annotations

import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from provenlattice.graph import PARSER_FACTS_VERSION, full_index
from provenlattice.incremental import incremental_update
from provenlattice.parsing.cpp import (
    A1_FALLBACK_ERROR_THRESHOLD, CppExtractor, CppTreeSitterParser,
    _a1_merge_parsed, _a1_strip_directives, tree_sitter_c, tree_sitter_cpp,
)
from provenlattice.models import ParsedFile, ParsedReference, ParsedSymbol

HAS_CPP_GRAMMARS = tree_sitter_c is not None and tree_sitter_cpp is not None

FIXTURE = Path(__file__).parent / "fixture_cpp" / "a1" / "a1_swallowed.cpp"
FIXTURE_DIR = Path(__file__).parent / "fixture_cpp" / "a1"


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

    def test_recovered_symbol_lines_match_real_source(self) -> None:
        # #171: recovered symbol coordinates must match the ORIGINAL source.
        text = FIXTURE.read_text(encoding="utf-8").splitlines()
        def_line = next(i + 1 for i, l in enumerate(text)
                        if "void AbstractDiskWriter::openFile" in l)
        parsed = CppTreeSitterParser("cpp").parse(FIXTURE, "a1_swallowed.cpp")
        openfile = next(s for s in parsed.symbols
                        if s.metadata.get("a1_recovered") and s.name == "openFile")
        self.assertEqual(openfile.start_line, def_line)
        self.assertGreater(openfile.end_line, def_line)

    def test_recovered_call_lines_match_real_source(self) -> None:
        text = FIXTURE.read_text(encoding="utf-8").splitlines()
        call_line = next(i + 1 for i, l in enumerate(text)
                         if "openExistingFile(totalLength);" in l)
        parsed = CppTreeSitterParser("cpp").parse(FIXTURE, "a1_swallowed.cpp")
        openfile = next(s for s in parsed.symbols
                        if s.metadata.get("a1_recovered") and s.name == "openFile")
        call = next(r for r in parsed.references
                    if r.type == "CALLS" and r.target == "openExistingFile"
                    and r.source_qualified_name == openfile.qualified_name)
        self.assertEqual(call.start_line, call_line)

    def test_strip_preserves_byte_offsets_and_crlf(self) -> None:
        crlf = chr(13) + chr(10)
        source = (
            "#define A 1" + crlf
            + "int x;" + crlf
            + "#define LONG_MACRO " + chr(92) + crlf
            + "  continued(1) " + chr(92) + crlf
            + "  more(2)" + crlf
            + "int y;" + crlf
        ).encode("utf-8")
        stripped = _a1_strip_directives(source)
        self.assertEqual(len(stripped), len(source))
        self.assertEqual(stripped.count(b"\n"), source.count(b"\n"))
        self.assertNotIn(b"#", stripped)
        self.assertIn(b"int x;", stripped)
        self.assertIn(b"int y;", stripped)
        # continuation lines blanked too
        self.assertNotIn(b"continued", stripped)
        self.assertNotIn(b"more(2)", stripped)

    def test_strip_preserves_multibyte_utf8_bytes(self) -> None:
        source = ("#注释 中文" + chr(10) + "int x;" + chr(10)).encode("utf-8")
        stripped = _a1_strip_directives(source)
        self.assertEqual(len(stripped), len(source))
        self.assertIn(b"int x;", stripped)

    def test_strip_directives_keeps_branch_text(self) -> None:
        source = b"#ifdef X\nint a;\n#else\nint b;\n#endif\nint c;\n"
        stripped = _a1_strip_directives(source)
        self.assertNotIn(b"#", stripped)
        self.assertIn(b"int a;", stripped)
        self.assertIn(b"int b;", stripped)
        self.assertIn(b"int c;", stripped)

    def test_parser_facts_version_bumped_to_4(self) -> None:
        # A1 principle 8: the fallback changes parse-time facts (recovered
        # symbols), so PARSER_FACTS_VERSION must be >= 4 (E3 was 3). Later
        # parse-time changes (e.g. R1 #167 -> 5) legitimately bump further.
        self.assertGreaterEqual(PARSER_FACTS_VERSION, 4)

    def test_stale_version3_cache_triggers_full_reparse_and_parity(self) -> None:
        # A1 principle 9: the version bump reuses the existing cache-upgrade
        # mechanism — a version-3 cache must not take the fast path and must
        # converge to the fresh full index after reparse.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "fixture"
            shutil.copytree(FIXTURE_DIR, root)
            incremental_db = Path(temp) / "incremental.db"
            full_db = Path(temp) / "full.db"
            full_index(root, incremental_db)
            # Simulate an old (version-3) cache: downgrade the File nodes'
            # parser-facts version in place.
            with closing(sqlite3.connect(incremental_db)) as connection:
                connection.execute(
                    "UPDATE nodes SET metadata = json_set(metadata, "
                    "'$.parsed.parser_facts_version', 3) WHERE kind = 'File'"
                )
                connection.commit()
            update = incremental_update(root, incremental_db)
            self.assertEqual(update["metrics"]["files_parsed"], 2,
                             "stale version-3 cache must trigger a full reparse")
            full_index(root, full_db)

            def snapshot(path: Path) -> dict[str, list[dict]]:
                with closing(sqlite3.connect(path)) as connection:
                    connection.row_factory = sqlite3.Row
                    return {
                        table: [
                            {key: value for key, value in dict(row).items()
                             if key not in {"generation", "boundary_dirty"}}
                            for row in connection.execute(f"SELECT * FROM {table} ORDER BY 1")
                        ]
                        for table in ("nodes", "edges", "shards", "raw_references")
                    }

            self.assertEqual(snapshot(incremental_db), snapshot(full_db))


if __name__ == "__main__":
    unittest.main()
