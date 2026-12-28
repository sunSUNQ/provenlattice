"""PL-01 hybrid retrieval contract tests (positive + negative examples).

Positive: explicit-identifier graph candidate; weak-identifier raw-reference
match; graph+text fusion dedup; text-only macro/constant coverage; candidate
cap; CLI command; not_built state.
Negative: plain words never probe the graph; text matches never appear in
``graph_facts``; absent terms yield ``empty``; text candidates carry no
``symbol_id``.
Determinism: repeated calls are byte-identical (frozen RRF k=60 contract).
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from provenlattice.cli import build_parser, run
from provenlattice.graph import full_index
from provenlattice.query import GraphQuery

HUB_SRC = (
    "def hub(x):\n"
    + "".join(f"    c{index:02d}(x)\n" for index in range(14))
    + "\n"
    + "".join(f"def c{index:02d}(x):\n    return x\n\n" for index in range(14))
    + "def process_buffer(x):\n    return stable_buffer(x)\n\n"
    + "def stable_buffer(x):\n    return x\n\n"
    + "def caller(x):\n    return process_buffer(x)\n"
)
IO_SRC = """RETURN_ERROR = 3
# make the stable output buffer mode work here
def make_stable(x):
    return x + RETURN_ERROR
"""
GHOST_SRC = """def uses_ghost(x):
    return ghost(x) + phantom(x)
"""


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def serialize(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class RetrievalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "repo"
        write(self.root / "src" / "hub.py", HUB_SRC)
        write(self.root / "src" / "io.py", IO_SRC)
        write(self.root / "src" / "ghost.py", GHOST_SRC)
        self.database = Path(self.temp.name) / "graph.db"
        full_index(self.root, self.database)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def retrieve(self, *args: str) -> dict:
        return run(build_parser().parse_args(
            ["retrieval", *args, "--database", str(self.database), "--json"]))

    def test_explicit_identifier_yields_graph_candidate(self) -> None:
        with GraphQuery(self.database) as query:
            result = query.retrieve("handle the hub dispatch", identifiers=["hub"])
        self.assertEqual(result["status"], "available")
        names = [candidate["name"] for candidate in result["candidates"]]
        self.assertIn("hub", names)
        graph = [candidate for candidate in result["candidates"] if candidate["name"] == "hub"][0]
        self.assertIn(graph["source"], {"graph", "graph+text"})
        self.assertTrue(graph["symbol_id"])
        self.assertIn("hub", [fact["name"] for fact in result["graph_facts"]])

    def test_plain_words_never_probe_graph(self) -> None:
        result = self.retrieve("make stable output buffer mode work")
        # "stable/buffer/output/mode/work" are plain words: no graph queries.
        self.assertEqual(result["graph_facts"], [])
        for candidate in result["candidates"]:
            self.assertNotEqual(candidate["source"], "graph")

    def test_text_only_candidate_has_no_symbol_id(self) -> None:
        result = self.retrieve("stable output buffer mode")
        text = [candidate for candidate in result["candidates"]
                if candidate["source"] in {"text", "graph+text"}]
        self.assertTrue(text)
        for candidate in text:
            self.assertIsNone(candidate["symbol_id"])
        # text evidence is delivered separately, never as graph facts
        self.assertNotIn("stable", [fact["name"] for fact in result["graph_facts"]])
        self.assertTrue(result["text_evidence"])
        for evidence in result["text_evidence"]:
            self.assertEqual(evidence["bm25_score"] > 0, True)

    def test_weak_identifier_substring_resolves_candidate(self) -> None:
        # "process_buf" (snake term, truncated name) resolves the called name
        # process_buffer via raw-references / DB prefix matching: a weak
        # identifier never present verbatim in the graph.
        with GraphQuery(self.database) as query:
            result = query.retrieve("process_buf error")
        names = [candidate["name"] for candidate in result["candidates"]]
        self.assertIn("process_buffer", names)

    def test_fusion_merges_same_file_into_graph_plus_text(self) -> None:
        with GraphQuery(self.database) as query:
            result = query.retrieve("make stable output buffer mode work",
                                    identifiers=["make_stable"])
        candidates = result["candidates"]
        files = [candidate["file"] for candidate in candidates]
        # io.py appears exactly once: the graph unit absorbed its text unit.
        self.assertEqual(files.count("src/io.py"), 1)
        merged = [candidate for candidate in candidates if candidate["file"] == "src/io.py"][0]
        self.assertEqual(merged["source"], "graph+text")
        self.assertTrue(merged["symbol_id"])
        self.assertTrue(merged["text_windows"])
        stats = result["fusion_stats"]
        self.assertEqual(stats["dedup_pairs"], stats["both"])
        self.assertGreaterEqual(stats["both"], 1)

    def test_candidate_limit_is_enforced(self) -> None:
        with GraphQuery(self.database) as query:
            result = query.retrieve("buffer mode output work", limit=2)
        self.assertLessEqual(len(result["candidates"]), 2)

    def test_absent_query_is_empty_status(self) -> None:
        with GraphQuery(self.database) as query:
            result = query.retrieve("zzzznonesuchterm")
        self.assertEqual(result["status"], "empty")
        self.assertEqual(result["candidates"], [])

    def test_repeated_calls_are_byte_identical(self) -> None:
        with GraphQuery(self.database) as query:
            first = query.retrieve("make stable output buffer mode work")
            second = query.retrieve("make stable output buffer mode work")
        self.assertEqual(serialize(first), serialize(second))

    def test_two_sessions_are_byte_identical(self) -> None:
        def one() -> str:
            with GraphQuery(self.database) as query:
                return serialize(query.retrieve("stable output buffer mode"))
        self.assertEqual(one(), one())

    def test_mode_text_excludes_graph_facts(self) -> None:
        result = self.retrieve("make stable output buffer mode work", "--mode", "text")
        self.assertEqual(result["graph_facts"], [])
        self.assertTrue(result["text_evidence"])
        for candidate in result["candidates"]:
            self.assertEqual(candidate["source"], "text")

    def test_mode_identifier_excludes_text_evidence(self) -> None:
        result = self.retrieve("hub", "--mode", "identifier",
                               "--identifier", "hub")
        self.assertEqual(result["text_evidence"], [])
        names = [candidate["name"] for candidate in result["candidates"]]
        self.assertIn("hub", names)
        hub = [candidate for candidate in result["candidates"]
               if candidate["name"] == "hub"][0]
        self.assertEqual(hub["source"], "graph")

    def test_cli_not_built_state(self) -> None:
        result = run(build_parser().parse_args(
            ["retrieval", "hub", "--database",
             str(Path(self.temp.name) / "missing.db"), "--json"]))
        self.assertEqual(result["status"], "not_built")

    def test_cli_rejects_zero_limit(self) -> None:
        import argparse
        with self.assertRaises(SystemExit):
            build_parser().parse_args(["retrieval", "hub", "--limit", "0"])

    def test_ambiguous_probe_is_preserved(self) -> None:
        # Two C/C++ definitions of the same function: the probe is ambiguous;
        # the chosen deterministic candidate is still delivered and the
        # ambiguity is surfaced verbatim (never silently resolved).
        write(self.root / "src" / "dup_a.cpp", "int same_name(int x) { return x; }\n")
        write(self.root / "src" / "dup_b.cpp",
              "int same_name(int x) { return x + 1; }\n")
        full_index(self.root, self.database)
        with GraphQuery(self.database) as query:
            result = query.retrieve("same_name dispatch", identifiers=["same_name"])
        self.assertEqual(result["status"], "available")
        self.assertTrue(result["ambiguity"])
        entry = result["ambiguity"][0]
        self.assertEqual(entry["name"], "same_name")
        self.assertGreaterEqual(len(entry["candidates"]), 2)
        # the chosen candidate is still a real symbol (no invented resolution)
        names = [candidate["name"] for candidate in result["candidates"]]
        self.assertIn("same_name", names)

    def test_path_mode_matches_file_paths(self) -> None:
        with GraphQuery(self.database) as query:
            result = query.retrieve("src/hub", modes=("path",))
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["text_evidence"], [])
        files = [candidate["file"] for candidate in result["candidates"]]
        self.assertIn("src/hub.py", files)
        hit = [candidate for candidate in result["candidates"]
               if candidate["file"] == "src/hub.py"][0]
        self.assertEqual(hit["kind"], "File")
        self.assertIsNone(hit["symbol_id"])

    def test_session_incremental_index_update_on_file_change(self) -> None:
        with GraphQuery(self.database) as query:
            before = query.retrieve("stable output buffer mode")
            version_before = before["index_stats"]["version"]
            write(self.root / "src" / "fresh.py",
                  "def fresh_feature(x):\n    return x\n")
            full_index(self.root, self.database)
            after = query.retrieve("stable output buffer mode")
            self.assertNotEqual(after["index_stats"]["version"], version_before)
            self.assertGreaterEqual(after["index_stats"]["index_files"],
                                    before["index_stats"]["index_files"])

    def test_graph_generation_is_reported(self) -> None:
        with GraphQuery(self.database) as query:
            result = query.retrieve("hub", identifiers=["hub"])
        self.assertEqual(result["graph_generation"], 1)


if __name__ == "__main__":
    unittest.main()
