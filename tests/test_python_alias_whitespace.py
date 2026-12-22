"""#219: aliased_import with TAB/whitespace separators must keep alias facts.

Regression from #213 (REG-001): the aliased_import branch split CST text on
the fixed string " as ", so legal TAB-separated aliases (`import a<TAB>as<TAB>b`,
`from m import x<TAB>as<TAB>y`) lost the alias: alias=None, raw_name contained
the whole "a\tas\tb" text, the alias mapping was missing, and calls through the
alias went from resolved to unresolved.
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


def facts(text: str, relative_path: str = "mod.py"):
    parsed, _ = parse_python(text, relative_path)
    return [(i.target, i.module, i.alias) for i in parsed.imports]


class AliasWhitespaceParseTests(unittest.TestCase):
    """Parse layer: module/target/alias correct for space/TAB/mixed."""

    def test_single_space_unchanged(self):
        self.assertEqual(facts("import a as b\n"), [("a", "a", "b")])
        self.assertEqual(facts("from m import x as y\n"), [("x", "m", "y")])

    def test_multi_space_alias(self):
        self.assertEqual(facts("import a  as  b\n"), [("a", "a", "b")])
        self.assertEqual(facts("from m import x  as  y\n"), [("x", "m", "y")])

    def test_tab_alias(self):
        self.assertEqual(facts("import a\tas\tb\n"), [("a", "a", "b")])
        self.assertEqual(facts("from m import x\tas\ty\n"), [("x", "m", "y")])

    def test_mixed_tab_space_alias(self):
        self.assertEqual(facts("import a\t as \tb\n"), [("a", "a", "b")])
        self.assertEqual(facts("from m import x \tas \ty\n"), [("x", "m", "y")])

    def test_relative_import_alias(self):
        self.assertEqual(facts("from .mod import x as y\n"), [("x", ".mod", "y")])
        self.assertEqual(facts("from .mod import x\tas\ty\n"), [("x", ".mod", "y")])

    def test_multi_item_imports_mixed(self):
        self.assertEqual(
            facts("import a as b, c\n"),
            [("a", "a", "b"), ("c", "c", None)],
        )
        self.assertEqual(
            facts("from m import x as y, z\n"),
            [("x", "m", "y"), ("z", "m", None)],
        )
        self.assertEqual(
            facts("import a\tas\tb, c\n"),
            [("a", "a", "b"), ("c", "c", None)],
        )

    def test_multiline_parenthesized_with_alias_comment_and_trailing_comma(self):
        text = (
            "from m import (\n"
            "    x as y,  # first\n"
            "    z,\n"
            ")\n"
        )
        self.assertEqual(
            facts(text),
            [("x", "m", "y"), ("z", "m", None)],
        )

    def test_wildcard_and_plain_names_unaffected(self):
        self.assertEqual(facts("from m import *\n"), [("*", "m", None)])
        self.assertEqual(
            facts("from m import x\n"),
            [("x", "m", None)],
        )

    def test_positions_valid(self):
        parsed, _ = parse_python(
            "import a\tas\tb\nfrom m import x\tas\ty\n", "mod.py")
        for item in parsed.imports:
            start = item.metadata["start_line"]
            end = item.metadata["end_line"]
            self.assertGreaterEqual(start, 1)
            self.assertGreaterEqual(end, start)


class AliasWhitespaceGraphTests(unittest.TestCase):
    """Persistence + relation layer: raw_name, modules, resolved targets."""

    def _build(self, caller_text: str):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            root = Path(td) / "repo"
            (root / "a.py").parent.mkdir(parents=True, exist_ok=True)
            (root / "a.py").write_text("def b():\n    pass\n", encoding="utf-8")
            (root / "m.py").write_text("def x():\n    pass\n", encoding="utf-8")
            (root / "caller.py").write_text(caller_text, encoding="utf-8")
            db = Path(td) / "graph.db"
            full_index(root, db)
            with closing(sqlite3.connect(db)) as con:
                con.row_factory = sqlite3.Row
                calls = con.execute(
                    "SELECT rr.raw_name, rr.target_module, rr.status, "
                    "rr.resolved_symbol_id, n.qualified_name "
                    "FROM raw_references rr "
                    "LEFT JOIN nodes n ON n.id = rr.resolved_symbol_id "
                    "WHERE rr.reference_type='CALLS' "
                    "ORDER BY rr.raw_name"
                ).fetchall()
                imports = con.execute(
                    "SELECT rr.raw_name, rr.target_module, rr.raw_name "
                    "FROM raw_references rr "
                    "WHERE rr.reference_type='IMPORTS' "
                    "ORDER BY rr.raw_name"
                ).fetchall()
            return [dict(r) for r in calls], [dict(r) for r in imports]

    def test_tab_aliases_resolve_to_real_targets(self):
        calls, imports = self._build(
            "import a\tas\tb\n"
            "from m import x\tas\ty\n"
            "b()\n"
            "y()\n"
        )
        # relation layer: both alias calls resolve to the real symbols.
        # `import a as b` keeps the call-site name (raw_name 'b', module 'a');
        # `from m import x as y` rewrites to the imported name (raw_name 'x').
        by_name = {c["raw_name"]: c for c in calls}
        self.assertEqual(set(by_name), {"b", "x"})
        self.assertEqual(by_name["b"]["status"], "resolved")
        self.assertEqual(by_name["x"]["status"], "resolved")
        self.assertIn("a.b", {c["qualified_name"] for c in calls})
        self.assertIn("m.x", {c["qualified_name"] for c in calls})
        # persistence layer: no raw_name containing the 'as' keyword text
        for row in imports:
            self.assertNotIn(" as ", row["raw_name"].replace("\t", " "))
            self.assertNotEqual(row["raw_name"], "")

    def test_space_aliases_still_resolve(self):
        calls, _ = self._build(
            "import a as b\n"
            "from m import x as y\n"
            "b()\n"
            "y()\n"
        )
        by_name = {c["raw_name"]: c for c in calls}
        self.assertEqual(by_name["b"]["status"], "resolved")
        self.assertEqual(by_name["x"]["status"], "resolved")


if __name__ == "__main__":
    unittest.main()
