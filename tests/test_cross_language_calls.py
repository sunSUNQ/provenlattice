"""CALLS language guard: resolved edges and exported candidates must agree."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from provenlattice.graph import full_index
from provenlattice.incremental import incremental_update
from provenlattice.resolver import CALL_KIND_VERSION


class CrossLanguageCallsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "repo"
        self.db = self.root.parent / "graph.db"

    def index(self, files):
        for name, text in files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        full_index(self.root, self.db)

    def call(self, name):
        with closing(sqlite3.connect(self.db)) as db:
            db.row_factory = sqlite3.Row
            row, = db.execute(
                "SELECT * FROM raw_references WHERE reference_type='CALLS' AND raw_name=?",
                (name,),
            )
            return dict(row)

    def assert_rejected(self, name):
        row = self.call(name)
        self.assertEqual(row["status"], "unresolved")
        self.assertIsNone(row["resolved_symbol_id"])
        self.assertEqual(json.loads(row["candidate_symbols"]), [])
        self.assertEqual(row["confidence"], 0)
        self.assertEqual(json.loads(row["metadata"])["demote_reason"], "language_incompatible")
        self.assertIsNotNone(row["start_line"])

    def test_global_fallback_and_qualified_name_do_not_cross_languages(self):
        self.index({
            "Use.java": "import static missing.Lib.check;\n"
                        "class Use { void run() { check(); new Widget(); cppOnly(); ok(); }"
                        " void ok() {} }",
            "other.py": "def check(): pass\ndef use(): cppOnlyFromPy()\n",
            "native.cpp": "struct Widget {}; void cppOnly() {} void cppOnlyFromPy() {}",
        })
        for name in ("check", "Widget", "cppOnly", "cppOnlyFromPy"):
            with self.subTest(name=name):
                self.assert_rejected(name)
        self.assertEqual(self.call("ok")["status"], "resolved")
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM edges WHERE type='CALLS'").fetchone()[0], 1)

    def test_filtering_an_ambiguous_short_name_never_promotes_the_survivor(self):
        self.index({
            "use.py": "def run(): collision()\n",
            "other.py": "def collision(): pass\n",
            "Other.java": "class Other { void collision() {} }",
        })
        row = self.call("collision")
        self.assertEqual(row["status"], "ambiguous")
        self.assertIsNone(row["resolved_symbol_id"])
        with closing(sqlite3.connect(self.db)) as db:
            target, = db.execute("SELECT id FROM nodes WHERE language='python' AND name='collision'")
        self.assertEqual(json.loads(row["candidate_symbols"]), [target[0]])

    def test_c_family_requires_linkage_or_direct_include(self):
        self.index({
            "db/use.c": '#include "gen/part.c.inc"\n'
                        "void use(void) { linked(); part(); unrelated(); private_fn(); }",
            "db/gen/part.c.inc": "static void part(void) {}",
            "other.cpp": 'extern "C" void linked() {}\nvoid unrelated() {}\n'
                         'extern "C" { static void private_fn() {} }',
            "cpp/use.cpp": '#include "../impl.c"\nvoid call() { included(); not_included(); }',
            "impl.c": "void included(void) {}",
            "elsewhere.c": "void not_included(void) {}",
        })
        for name in ("linked", "part", "included"):
            with self.subTest(name=name):
                self.assertEqual(self.call(name)["status"], "resolved")
        for name in ("unrelated", "private_fn", "not_included"):
            with self.subTest(name=name):
                self.assert_rejected(name)

    def test_basename_collision_is_not_include_evidence(self):
        self.index({
            "src/use.c": '#include "part.inc"\nvoid run(void) { wrong(); }',
            "src/part.inc": "void other(void) {}",
            "unrelated/part.inc": "void wrong(void) {}",
        })
        self.assert_rejected("wrong")

    def test_linkage_changes_revalidate_unchanged_caller(self):
        definition = "void target(void) {}"
        self.index({"use.c": "void run(void) { target(); }", "api.cpp": definition})
        self.assert_rejected("target")
        for prefix, status in (('extern "C" ', "resolved"), ("", "unresolved")):
            with self.subTest(prefix=prefix):
                (self.root / "api.cpp").write_text(prefix + definition, encoding="utf-8")
                incremental_update(self.root, self.db)
                row = self.call("target")
                self.assertEqual(row["status"], status)
                clean = self.root.parent / f"{status}.db"
                full_index(self.root, clean)
                with closing(sqlite3.connect(clean)) as db:
                    expected = db.execute(
                        "SELECT resolved_symbol_id, candidate_symbols FROM raw_references "
                        "WHERE reference_type='CALLS'"
                    ).fetchone()
                    self.assertEqual((row["resolved_symbol_id"], row["candidate_symbols"]), expected)

    def test_previous_version_and_current_cache_cannot_restore_a_foreign_target(self):
        self.index({
            "caller.c": "void run(void) { foreign(); }",
            "target.cpp": "void foreign() {}",
        })
        self.assertEqual(CALL_KIND_VERSION, 10)
        for version in (CALL_KIND_VERSION - 1, CALL_KIND_VERSION):
            with self.subTest(version=version), closing(sqlite3.connect(self.db)) as db:
                target, = db.execute("SELECT id FROM nodes WHERE name='foreign'").fetchone()
                db.execute(
                    "UPDATE raw_references SET status='resolved', resolved_symbol_id=?, "
                    "candidate_symbols=?, metadata=? WHERE raw_name='foreign'",
                    (target, json.dumps([target]), json.dumps({"call_kind_version": version})),
                )
                db.commit()
                # Change a different file, leaving the caller eligible for reuse.
                (self.root / "extra.c").write_text(f"void extra{version}(void) {{}}", encoding="utf-8")
                incremental_update(self.root, self.db)
                self.assert_rejected("foreign")
                self.assertEqual(db.execute("SELECT count(*) FROM edges WHERE type='CALLS'").fetchone()[0], 0)
