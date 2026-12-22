"""P004: C/C++ preproc_include end_line must stay within the file.

Regression for EXP-006/EXP-007 observation: when a `#include` node ends at the
last line and the trailing newline is part of the node, the base parser's
`bisect_right(line_starts, end_byte)` computed `end_line = line_count + 1`.
Inclusive-end semantics require the line of the last content byte
(`end_byte - 1`), for LF, CRLF and files with or without a final newline.
"""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from provenlattice.graph import full_index
from provenlattice.parser import parse_file_with_diagnostics


def parse_c(text: str, relative_path: str = "src/main.c"):
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        path = Path(td) / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))
        parsed, diagnostics = parse_file_with_diagnostics(
            path, relative_path, "c")
        return parsed, diagnostics


class IncludeEndLineTests(unittest.TestCase):
    def assert_include_span(self, text, expected_start, expected_end):
        parsed, _ = parse_c(text)
        includes = [item for item in parsed.imports
                    if item.metadata.get("syntax") == "preproc_include"]
        self.assertEqual(len(includes), 1)
        item = includes[0]
        self.assertEqual(item.metadata["start_line"], expected_start)
        self.assertEqual(item.metadata["end_line"], expected_end)
        lines = text.decode("utf-8").splitlines() if isinstance(text, bytes) else text.splitlines()
        self.assertLessEqual(item.metadata["end_line"], len(lines))
        self.assertIn("#include", lines[item.metadata["start_line"] - 1])

    def test_lf_include_as_last_line(self):
        self.assert_include_span(b"#include \"a.h\"\n", 1, 1)

    def test_crlf_include_as_last_line(self):
        self.assert_include_span(b"#include \"a.h\"\r\n", 1, 1)

    def test_include_without_trailing_newline(self):
        self.assert_include_span(b"#include \"a.h\"", 1, 1)

    def test_lf_include_on_non_last_line(self):
        self.assert_include_span(
            b"int x;\n#include \"a.h\"\nvoid f(void) {}\n", 2, 2)

    def test_crlf_include_on_last_line_after_prior_lines(self):
        self.assert_include_span(
            b"int x;\r\n#include \"b.h\"\r\n", 2, 2)

    def test_five_original_last_line_shapes_no_out_of_range_end(self):
        shapes = [
            b"// line\n#include \"transaction_log.h\"\n",
            b"// line\n#include \"convenience.h\"\r\n",
            b"#include \"xxhash.cc\"",
            b"// l1\r\n// l2\r\n#include \"toku_portability.h\"\r\n",
            b"// l1\n// l2\n#include \"omt.h\"\n",
        ]
        for index, text in enumerate(shapes):
            with self.subTest(index=index):
                parsed, _ = parse_c(text, f"src/case_{index}.h")
                item = next(i for i in parsed.imports
                            if i.metadata.get("syntax") == "preproc_include")
                lines = text.decode("utf-8").splitlines()
                self.assertEqual(item.metadata["end_line"],
                                 item.metadata["start_line"])
                self.assertLessEqual(item.metadata["end_line"], len(lines))

    def test_full_index_raw_reference_end_line_within_file(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            root = Path(td) / "repo"
            path = root / "src" / "main.h"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"#include \"a.h\"\r\n")
            db = Path(td) / "graph.db"
            full_index(root, db)
            with closing(sqlite3.connect(db)) as con:
                rows = con.execute(
                    "SELECT start_line, end_line, path FROM raw_references rr "
                    "JOIN files f ON f.file_id=rr.file_id "
                    "WHERE rr.reference_type='IMPORTS' AND f.path LIKE '%.h'"
                ).fetchall()
            self.assertTrue(rows)
            for start, end, rel in rows:
                source = (root / rel).read_bytes().decode("utf-8")
                self.assertLessEqual(end, len(source.splitlines()))
                self.assertGreaterEqual(end, start)


if __name__ == "__main__":
    unittest.main()
