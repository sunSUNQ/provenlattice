"""P003: Python multi-line `from ... import (...)` must not emit empty names.

Regression for EXP-006/EXP-007 observation: trailing commas in parenthesized
multi-line import lists produced a fourth empty `ParsedImport.target` (raw_name
'') in RocksDB Python files. Legal names, aliases, counts, modules and
positions must stay correct; relative imports and comments are covered.
"""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from provenlattice.graph import full_index
from provenlattice.parser import parse_file_with_diagnostics


def parse_python(text: str, relative_path: str = "mod.py"):
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        path = Path(td) / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        parsed, diagnostics = parse_file_with_diagnostics(
            path, relative_path, "python")
        return parsed, diagnostics


class PythonMultilineImportTests(unittest.TestCase):
    def test_multiline_trailing_comma_does_not_emit_empty_target(self):
        parsed, _ = parse_python(
            "from pkg import (\n"
            "    a,\n"
            "    b,\n"
            ")\n",
            "mod.py",
        )
        self.assertEqual([item.target for item in parsed.imports], ["a", "b"])
        self.assertEqual([item.alias for item in parsed.imports], [None, None])
        self.assertEqual({item.module for item in parsed.imports}, {"pkg"})

    def test_multiline_alias_and_comment_keep_aliases_and_positions(self):
        text = (
            "from .mod import (\n"
            "    a as z,  # first\n"
            "    b,\n"
            ")\n"
        )
        parsed, _ = parse_python(text, "sub/mod.py")
        self.assertEqual([item.target for item in parsed.imports], ["a", "b"])
        self.assertEqual([item.alias for item in parsed.imports], ["z", None])
        self.assertEqual([item.module for item in parsed.imports], [".mod", ".mod"])
        for item in parsed.imports:
            start = item.metadata["start_line"]
            end = item.metadata["end_line"]
            self.assertGreaterEqual(start, 1)
            self.assertGreaterEqual(end, start)

    def test_relative_import_with_single_trailing_comma(self):
        parsed, _ = parse_python(
            "from . import (\n"
            "    x,\n"
            ")\n",
            "pkg/__init__.py",
        )
        self.assertEqual([item.target for item in parsed.imports], ["x"])
        self.assertEqual([item.module for item in parsed.imports], ["."])

    def test_plain_import_and_backslash_continuation_unchanged(self):
        parsed, _ = parse_python(
            "import a as x, b\nimport c, \\\n d\n",
            "mod.py",
        )
        self.assertEqual(
            [(item.module, item.alias) for item in parsed.imports],
            [("a", "x"), ("b", None), ("c", None), ("d", None)],
        )

    def test_four_rocksdb_shapes_no_empty_raw_name(self):
        files = {
            "tools/advisor/advisor/db_bench_runner.py": (
                "from advisor.db_stats_fetcher import (\n"
                "    DatabasePerfContext,\n"
                "    DatabasePerfContextOptions,\n"
                "    DatabasePerfContextStats,\n"
                ")\n"
            ),
            "tools/block_cache_analyzer/block_cache_pysim_test.py": (
                "from block_cache_analyzer import (\n"
                "    BlockCacheTraceAnalyzer,\n"
                "    BlockCacheTracePoint,\n"
                ")\n"
            ),
            "tools/cpu_corruption_injector/runner.py": (
                "from cpu_corruption_injector import (\n"
                "    CorruptionInjector,\n"
                "    Engine,\n"
                ")\n"
            ),
            "tools/cpu_corruption_injector/runner_build.py": (
                "from cpu_corruption_injector import (\n"
                "    Builder,\n"
                "    Options,\n"
                ")\n"
            ),
        }
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            root = Path(td) / "repo"
            for relative, text in files.items():
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            db = Path(td) / "graph.db"
            full_index(root, db)
            with closing(sqlite3.connect(db)) as con:
                empty = con.execute(
                    "SELECT count(*) FROM raw_references WHERE raw_name=''"
                ).fetchone()[0]
                imports = con.execute(
                    "SELECT count(*) FROM raw_references WHERE reference_type='IMPORTS'"
                ).fetchone()[0]
            self.assertEqual(empty, 0)
            self.assertEqual(imports, 9)

    def test_empty_name_is_never_produced_in_any_list_form(self):
        cases = [
            ("from a import (b,)\n", ["b"]),
            ("from a import (b, c,)\n", ["b", "c"]),
            ("from a import (b as x, c as y,)\n", ["b", "c"]),
        ]
        for text, expected in cases:
            parsed, _ = parse_python(text, "mod.py")
            with self.subTest(text=text):
                self.assertEqual([item.target for item in parsed.imports], expected)



    def test_wildcard_import_keeps_star_fact(self):
        """`from a import *` must keep the '*' IMPORTS fact (review CHANGES)."""
        parsed, _ = parse_python("from a import *\n", "mod.py")
        self.assertEqual(
            [(item.target, item.module, item.alias) for item in parsed.imports],
            [("*", "a", None)],
        )

    def test_relative_wildcard_import_keeps_star_fact(self):
        parsed, _ = parse_python("from .mod import *\n", "sub/mod.py")
        self.assertEqual(
            [(item.target, item.module, item.alias) for item in parsed.imports],
            [("*", ".mod", None)],
        )
if __name__ == "__main__":
    unittest.main()
