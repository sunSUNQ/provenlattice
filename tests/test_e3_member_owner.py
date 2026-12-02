from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from provenlattice.graph import PARSER_FACTS_VERSION, full_index
from provenlattice.incremental import incremental_update
from provenlattice.parsing.cpp import CppTreeSitterParser, tree_sitter_c, tree_sitter_cpp


HAS_CPP_GRAMMARS = tree_sitter_c is not None and tree_sitter_cpp is not None

E3_DIR = Path(__file__).parent / "fixture_cpp" / "e3"

# Expected CALLS owners inside e3_member_owner.cpp bodies. Each equals the
# defining node's qualified_name (B1-1); the two ns.Service.run entries are the
# overload pair (folding semantics unchanged, B3-overload). "" is the file-level
# global_init call point: a genuine File fallback that must carry the
# owner_fallback diagnostic marker (B2-5 shape).
EXPECTED_MEMBER_OWNERS = [
    "Foo.bar", "Foo.baz",
    "ns.Service.run", "ns.Service.run",
    "Outer.Inner.m", "demo2.Widget.work",
    "Box<T>.put", "A.f", "B.f", "free_fn",
]

EXPECTED_SYMBOLS = {
    "helper_global", "Foo", "Foo.bar", "Foo.baz",
    "ns", "ns.Service", "ns.Service.run",
    "Outer", "Outer.Inner", "Outer.Inner.m",
    "demo2", "demo2.Widget", "demo2.Widget.work",
    "Box", "Box<T>.put", "A", "A.f", "B", "B.f", "free_fn",
}


def e3_db_rows(root: Path, db: Path) -> list[sqlite3.Row]:
    full_index(root, db)
    with closing(sqlite3.connect(db)) as connection:
        connection.row_factory = sqlite3.Row
        return [dict(row) for row in connection.execute("SELECT * FROM raw_references ORDER BY id")]


@unittest.skipUnless(HAS_CPP_GRAMMARS, "tree-sitter-c and tree-sitter-cpp are required")
class E3MemberOwnerTests(unittest.TestCase):
    def _parse(self, name: str):
        return CppTreeSitterParser("cpp").parse(E3_DIR / name, name)

    def test_out_of_line_owners_match_symbol_qualified_names(self) -> None:
        parsed = self._parse("e3_member_owner.cpp")
        symbols = {symbol.qualified_name for symbol in parsed.symbols}
        self.assertTrue(EXPECTED_SYMBOLS <= symbols, f"missing symbols: {EXPECTED_SYMBOLS - symbols}")
        calls = [ref for ref in parsed.references if ref.type == "CALLS" and ref.target == "helper_global"]
        sources = sorted(ref.source_qualified_name for ref in calls)
        self.assertEqual(sources, sorted([*EXPECTED_MEMBER_OWNERS, ""]))
        for source in sources:
            if source:
                self.assertIn(source, symbols)

    def test_cross_file_out_of_line_owner(self) -> None:
        parsed = self._parse("e3_multi.cpp")
        symbols = {symbol.qualified_name for symbol in parsed.symbols}
        self.assertIn("Remote.ping", symbols)
        self.assertIn("helper_hpp", symbols)
        calls = [ref for ref in parsed.references if ref.type == "CALLS" and ref.target == "helper_hpp"]
        self.assertEqual([ref.source_qualified_name for ref in calls], ["Remote.ping"])

    def test_resolution_edges_and_owner_fallback_marker(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "graph.db"
            full_index(E3_DIR, db)
            with closing(sqlite3.connect(db)) as connection:
                connection.row_factory = sqlite3.Row
                fallback_rows = [
                    dict(row) for row in connection.execute(
                        "SELECT raw_name, json_extract(metadata, '$.intended_source') AS intended "
                        "FROM raw_references WHERE json_extract(metadata, '$.owner_fallback') = 'file'"
                    )
                ]
                raw_call_rows = [
                    dict(row) for row in connection.execute(
                        "SELECT raw_name, owner_symbol_id FROM raw_references WHERE reference_type = 'CALLS'"
                    )
                ]
                edge_rows = [
                    dict(row) for row in connection.execute(
                        "SELECT src.kind AS src_kind, src.qualified_name AS src_qn, "
                        "dst.qualified_name AS dst_qn, e.type AS type "
                        "FROM edges e JOIN nodes src ON e.src_id = src.id "
                        "JOIN nodes dst ON e.dst_id = dst.id WHERE e.type = 'CALLS'"
                    )
                ]
        # Exactly one genuine file-scope call point falls back to File, and it
        # carries the diagnostic marker with the original (missed) owner value.
        self.assertEqual(len(fallback_rows), 1)
        self.assertEqual(fallback_rows[0]["raw_name"], "helper_global")
        self.assertEqual(fallback_rows[0]["intended"], "")
        # 11 CALLS rows for helper_global (10 from bodies + 1 file-level) plus
        # 1 cross-file row: overload folding stays at the raw layer (2 rows for
        # ns.Service.run), existing semantics unchanged.
        self.assertEqual(len(raw_call_rows), 12)
        # Every member/free-function CALLS edge resolves to the function node
        # (no File caller); the overload pair folds into a single edge because
        # edge_id is (source, target, type) — existing folding behavior.
        file_edges = [row for row in edge_rows if row["src_kind"] == "File"]
        self.assertEqual(len(file_edges), 1)
        member_edges = [row for row in edge_rows if row["src_kind"] != "File"]
        self.assertEqual(sorted({row["src_qn"] for row in member_edges}),
                         sorted({*EXPECTED_MEMBER_OWNERS, "Remote.ping"}))
        self.assertEqual({row["dst_qn"] for row in member_edges}, {"helper_global", "helper_hpp"})

    def test_incremental_full_parity_after_version_bump(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "fixture"
            shutil.copytree(E3_DIR, root)
            incremental_db = Path(temp) / "incremental.db"
            full_db = Path(temp) / "full.db"
            full_index(root, incremental_db)
            update = incremental_update(root, incremental_db)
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
            # Unchanged tree: cache-upgrade fast path under version 3 must not
            # reparse anything.
            self.assertEqual(update["metrics"]["files_parsed"], 0)

    def test_parser_facts_version_bumped(self) -> None:
        # E3 introduced PARSER_FACTS_VERSION 3. Later parse-time fact changes
        # legitimately bump further (e.g. A1 #166 -> 4); the pin only guards
        # against the constant being reverted below E3's baseline.
        self.assertGreaterEqual(PARSER_FACTS_VERSION, 3)


if __name__ == "__main__":
    unittest.main()
