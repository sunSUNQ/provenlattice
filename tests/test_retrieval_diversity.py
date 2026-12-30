"""PL-05 hybrid fusion diversity and evidence retention contract tests."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from provenlattice.graph import full_index
from provenlattice.query import GraphQuery
from provenlattice.retrieval import RetrievalCandidate, _fuse

DOMINANT_SRC = "".join(
    f"def dominant_{name}(x):\n    return x\n\n"
    for name in ("alpha", "beta", "gamma", "delta", "epsilon", "zeta"))
NOTES_SRC = (
    "def notes_target(x):\n    return x\n\n"
    "# diversity representative evidence note\n")
PLAIN_SRC = (
    "# diversity representative evidence note\n"
    "# more evidence representative\n")


def graph_symbol(name: str, file: str, start: int = 1, *,
                 symbol_id: str | None = None,
                 entry: tuple[str, ...] = ("c0_exact",),
                 kind: str = "Function") -> RetrievalCandidate:
    return RetrievalCandidate(
        name=name, kind=kind, file=file, start_line=start, end_line=start + 1,
        symbol_id=symbol_id if symbol_id is not None else f"sym:{name}:{file}:{start}",
        source="graph", rank=0, entry_source=list(entry))


def graph_path(file: str) -> RetrievalCandidate:
    return RetrievalCandidate(
        name=Path(file).name, kind="File", file=file, start_line=None,
        end_line=None, symbol_id=None, source="graph", rank=0,
        entry_source=["path_term"])


def text_file(file: str, rank_line: int = 1,
              windows: list[dict] | None = None) -> RetrievalCandidate:
    if windows is None:
        windows = [{"start_line": 1, "end_line": 13, "rank": rank_line}]
    return RetrievalCandidate(
        name=Path(file).name, kind="File", file=file, start_line=1,
        end_line=13, symbol_id=None, source="text", rank=0,
        entry_source=["bm25"], text_windows=windows)


def serialize(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class FusionDiversityUnitTests(unittest.TestCase):
    def test_single_file_does_not_fill_limit_and_text_file_is_protected(self) -> None:
        def run():
            graph = [graph_symbol(f"a{index:02d}", "src/a.py", index)
                     for index in range(1, 11)]
            text = [text_file("src/b.py", windows=[
                {"start_line": 2, "end_line": 14, "rank": 1}])]
            return _fuse(graph, text, 5)

        results, stats = run()
        names = [candidate.name for candidate in results]
        self.assertEqual(len(results), 5)
        self.assertIn("b.py", names)
        self.assertLess(
            sum(1 for candidate in results if candidate.file == "src/a.py"), 5)
        self.assertIn("a01", names)
        by_name = {candidate.name: candidate for candidate in results}
        text_hit = by_name["b.py"]
        self.assertEqual(text_hit.source, "text")
        self.assertIsNone(text_hit.symbol_id)
        self.assertEqual(text_hit.text_windows,
                         [{"start_line": 2, "end_line": 14, "rank": 1}])
        self.assertEqual([candidate.rank for candidate in results],
                         [1, 2, 3, 4, 5])
        self.assertEqual(stats, {
            "units_total": 11, "units_final": 5, "only_graph": 4,
            "only_text": 1, "both": 0, "lost_after_fusion": 6,
            "new_after_fusion": 0, "dedup_pairs": 0, "rrf_k": 60})
        again_results, again_stats = run()
        self.assertEqual(
            serialize([candidate.to_dict() for candidate in results]),
            serialize([candidate.to_dict() for candidate in again_results]))
        self.assertEqual(stats, again_stats)

    def test_text_representatives_and_graph_file_reps_are_bounded(self) -> None:
        def run(limit: int):
            graph = [
                graph_symbol("graph_a", "src/a.py", 1),
                graph_symbol("graph_b", "src/b.py", 2),
            ]
            text = [text_file(f"src/t{index}.py", index,
                              windows=[{"start_line": index, "end_line": index + 12}])
                    for index in range(1, 6)]
            return _fuse(graph, text, limit)

        results, stats = run(5)
        names = {candidate.name for candidate in results}
        self.assertEqual(len(results), 5)
        self.assertEqual(names,
                         {"graph_a", "graph_b", "t1.py", "t2.py", "t3.py"})
        for candidate in results:
            if candidate.file.startswith("src/t"):
                self.assertEqual(candidate.source, "text")
                self.assertIsNone(candidate.symbol_id)
                self.assertTrue(candidate.text_windows)
            else:
                self.assertEqual(candidate.source, "graph")
                self.assertTrue(candidate.symbol_id)
        self.assertEqual(stats["units_total"], 7)
        self.assertEqual(stats["units_final"], 5)
        self.assertEqual(stats["only_graph"], 2)
        self.assertEqual(stats["only_text"], 3)
        self.assertEqual(stats["both"], 0)
        self.assertEqual(stats["lost_after_fusion"], 2)

        small, _ = run(2)
        self.assertEqual({candidate.name for candidate in small},
                         {"graph_a", "t1.py"})
        single, _ = run(1)
        self.assertEqual(len(single), 1)
        self.assertEqual(single[0].name, "graph_a")

    def test_same_file_graph_and_text_fusion_is_identity_safe(self) -> None:
        windows_x = [{"start_line": 1, "end_line": 13}]
        windows_p = [{"start_line": 2, "end_line": 14}]
        windows_z = [{"start_line": 3, "end_line": 15}]
        graph = [
            graph_symbol("x1", "src/x.py", 1, symbol_id="sym:x1"),
            graph_symbol("x2", "src/x.py", 5, symbol_id="sym:x2",
                         entry=("db_prefix",)),
            graph_path("src/p.py"),
            graph_symbol("y1", "src/y.py", 9, symbol_id="sym:y1",
                         entry=("derived_camel",)),
            graph_symbol("x1", "src/x.py", 1, symbol_id="sym:x1",
                         entry=("derived_camel",)),
        ]
        text = [
            text_file("src/x.py", windows=windows_x),
            text_file("src/p.py", windows=windows_p),
            text_file("src/z.py", windows=windows_z),
        ]
        results, stats = _fuse(graph, text, 15)
        self.assertEqual(len(results), 5)
        self.assertEqual(stats["units_total"], 5)
        self.assertEqual(stats["units_final"], 5)
        self.assertEqual(stats["both"], 3)
        self.assertEqual(stats["only_graph"], 1)
        self.assertEqual(stats["only_text"], 1)
        self.assertEqual(stats["dedup_pairs"], stats["both"])
        by_identity = {(candidate.name, candidate.file): candidate
                       for candidate in results}
        x1 = by_identity[("x1", "src/x.py")]
        x2 = by_identity[("x2", "src/x.py")]
        self.assertEqual(x1.symbol_id, "sym:x1")
        self.assertEqual(x2.symbol_id, "sym:x2")
        self.assertNotEqual(x1.symbol_id, x2.symbol_id)
        self.assertEqual((x1.start_line, x1.end_line), (1, 2))
        self.assertEqual((x2.start_line, x2.end_line), (5, 6))
        self.assertEqual(x1.source, "graph+text")
        self.assertEqual(x2.source, "graph+text")
        self.assertEqual(x1.text_windows, windows_x)
        self.assertEqual(x2.text_windows, windows_x)
        self.assertEqual(sorted(x1.entry_source), ["c0_exact", "derived_camel"])
        self.assertAlmostEqual(x1.rrf_score,
                               1.0 / (60 + 1) + 1.0 / (60 + 1), places=6)
        self.assertAlmostEqual(x2.rrf_score,
                               1.0 / (60 + 2) + 1.0 / (60 + 1), places=6)
        self.assertEqual(sum(1 for candidate in results
                             if candidate.name == "x1"), 1)
        path_hit = by_identity[("p.py", "src/p.py")]
        self.assertEqual(path_hit.source, "graph+text")
        self.assertIsNone(path_hit.symbol_id)
        self.assertEqual(path_hit.entry_source, ["path_term"])
        self.assertEqual(path_hit.text_windows, windows_p)
        y1 = by_identity[("y1", "src/y.py")]
        self.assertEqual(y1.source, "graph")
        self.assertEqual(y1.text_windows, [])
        z = by_identity[("z.py", "src/z.py")]
        self.assertEqual(z.source, "text")
        self.assertIsNone(z.symbol_id)
        self.assertEqual(z.text_windows, windows_z)

    def test_high_value_graph_protection_excludes_weak_and_path(self) -> None:
        def run(limit: int):
            graph = [
                graph_symbol("weak_one", "src/w.py", 1,
                             entry=("weak_raw_reference",)),
                graph_path("src/p.py"),
                graph_symbol("def_one", "src/d.py", 2, entry=("db_prefix",)),
                graph_symbol("def_two", "src/e.py", 3, entry=("derived_snake",)),
            ]
            return _fuse(graph, [text_file("src/t.py")], limit)

        results, stats = run(2)
        names = {candidate.name for candidate in results}
        self.assertEqual(names, {"def_one", "t.py"})
        self.assertEqual(stats["only_graph"], 1)
        self.assertEqual(stats["only_text"], 1)

        results3, _ = run(3)
        self.assertEqual({candidate.name for candidate in results3},
                         {"def_one", "def_two", "t.py"})

        results4, _ = run(4)
        names4 = [candidate.name for candidate in results4]
        self.assertEqual(len(results4), 4)
        self.assertIn("weak_one", names4)
        self.assertNotIn("p.py", names4)
        self.assertEqual(names4[0], "t.py")
        self.assertEqual(names4[1], "weak_one")

    def test_limit_boundaries_and_single_file_fill(self) -> None:
        def run(graph_count: int, text_count: int, limit: int):
            graph = [graph_symbol(f"a{index:02d}", "src/a.py", index)
                     for index in range(1, graph_count + 1)]
            text = [text_file(f"src/t{index}.py", index)
                    for index in range(1, text_count + 1)]
            return _fuse(graph, text, limit)

        for limit in (1, 2, 3, 5, 15):
            results, stats = run(10, 1, limit)
            expected_size = min(limit, 11)
            self.assertEqual(len(results), expected_size)
            self.assertLessEqual(len(results), limit)
            self.assertEqual([candidate.rank for candidate in results],
                             list(range(1, expected_size + 1)))
            scores = [candidate.rrf_score for candidate in results]
            self.assertEqual(scores, sorted(scores, reverse=True))
            self.assertEqual(stats["units_total"], 11)
            self.assertEqual(stats["units_final"], expected_size)
            self.assertEqual(stats["lost_after_fusion"], 11 - expected_size)
            self.assertEqual(stats["only_graph"] + stats["only_text"]
                             + stats["both"], expected_size)
            self.assertEqual(stats["rrf_k"], 60)
            again, again_stats = run(10, 1, limit)
            self.assertEqual(
                serialize([candidate.to_dict() for candidate in results]),
                serialize([candidate.to_dict() for candidate in again]))
            self.assertEqual(stats, again_stats)

        single_file, stats = run(10, 0, 5)
        self.assertEqual([candidate.name for candidate in single_file],
                         ["a01", "a02", "a03", "a04", "a05"])
        self.assertEqual(stats["units_final"], 5)
        self.assertEqual(stats["only_graph"], 5)

        mixed, _ = run(10, 0, 5)
        self.assertEqual(len(mixed), 5)

        graph = [graph_symbol(f"a{index:02d}", "src/a.py", index)
                 for index in range(1, 11)]
        graph.append(graph_symbol("b_only", "src/b.py", 1,
                                  entry=("weak_raw_reference",)))
        results, stats = _fuse(graph, [], 5)
        self.assertEqual(len(results), 5)
        self.assertEqual(sum(1 for candidate in results
                             if candidate.file == "src/a.py"), 4)
        self.assertEqual(sum(1 for candidate in results
                             if candidate.file == "src/b.py"), 1)
        self.assertEqual(stats["units_total"], 11)
        self.assertEqual(stats["units_final"], 5)

    def test_path_text_only_and_empty_fusion(self) -> None:
        path_results, path_stats = _fuse(
            [graph_path("src/a.py"), graph_path("src/b.py")], [], 15)
        self.assertEqual([candidate.name for candidate in path_results],
                         ["a.py", "b.py"])
        self.assertTrue(all(candidate.source == "graph" for candidate in path_results))
        self.assertTrue(all(candidate.symbol_id is None for candidate in path_results))
        self.assertEqual(path_stats["only_graph"], 2)

        text_candidates = [text_file("src/t1.py", 1), text_file("src/t2.py", 2),
                           text_file("src/t3.py", 3)]
        text_results, text_stats = _fuse([], text_candidates, 2)
        self.assertEqual([candidate.name for candidate in text_results],
                         ["t1.py", "t2.py"])
        self.assertTrue(all(candidate.source == "text" for candidate in text_results))
        self.assertTrue(all(candidate.symbol_id is None for candidate in text_results))
        self.assertTrue(all(candidate.text_windows for candidate in text_results))
        self.assertEqual(text_stats["only_text"], 2)
        self.assertEqual(text_stats["lost_after_fusion"], 1)

        empty_results, empty_stats = _fuse([], [], 15)
        self.assertEqual(empty_results, [])
        self.assertEqual(empty_stats["units_total"], 0)
        self.assertEqual(empty_stats["units_final"], 0)
        self.assertEqual(empty_stats["lost_after_fusion"], 0)


class RetrievalDiversityIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "repo"
        for relative, text in (("src/dominant.py", DOMINANT_SRC),
                               ("src/notes.py", NOTES_SRC),
                               ("src/plain.py", PLAIN_SRC)):
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        self.database = Path(self.temp.name) / "graph.db"
        full_index(self.root, self.database)
        self.identifiers = [
            "dominant_alpha", "dominant_beta", "dominant_gamma",
            "dominant_delta", "dominant_epsilon", "dominant_zeta",
            "notes_target",
        ]
        self.task = "diversity representative evidence"

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_hybrid_retrieval_protects_files_and_preserves_sources(self) -> None:
        with GraphQuery(self.database) as query:
            first = query.retrieve(
                self.task, identifiers=self.identifiers,
                modes=("identifier", "text"), limit=5)
            second = query.retrieve(
                self.task, identifiers=self.identifiers,
                modes=("identifier", "text"), limit=5)
        self.assertEqual(serialize(first), serialize(second))
        self.assertEqual(first["status"], "available")
        self.assertEqual(len(first["candidates"]), 5)
        files = [candidate["file"] for candidate in first["candidates"]]
        self.assertLess(files.count("src/dominant.py"), 5)
        self.assertIn("src/plain.py", files)
        self.assertIn("src/notes.py", files)
        plain = [candidate for candidate in first["candidates"]
                 if candidate["file"] == "src/plain.py"][0]
        self.assertEqual(plain["source"], "text")
        self.assertIsNone(plain["symbol_id"])
        self.assertTrue(plain["text_windows"])
        notes = [candidate for candidate in first["candidates"]
                 if candidate["name"] == "notes_target"][0]
        self.assertEqual(notes["source"], "graph+text")
        self.assertTrue(notes["symbol_id"])
        self.assertTrue(notes["text_windows"])
        facts = first["graph_facts"]
        self.assertTrue(facts)
        self.assertTrue(all(fact["symbol_id"] for fact in facts))
        self.assertNotIn("src/plain.py", [fact["file"] for fact in facts])
        self.assertIn("src/plain.py",
                      [item["file"] for item in first["text_evidence"]])
        stats = first["fusion_stats"]
        self.assertEqual(stats["units_total"], 8)
        self.assertEqual(stats["units_final"], 5)
        self.assertEqual(stats["lost_after_fusion"], 3)
        self.assertEqual(stats["only_graph"] + stats["only_text"]
                         + stats["both"], 5)
        self.assertEqual(stats["dedup_pairs"], stats["both"])
        self.assertEqual(stats["rrf_k"], 60)

    def test_single_modes_and_empty_retrieval_do_not_degrade(self) -> None:
        with GraphQuery(self.database) as query:
            identifier = query.retrieve(
                "", identifiers=["dominant_alpha", "dominant_beta"],
                modes=("identifier",), limit=15)
            path = query.retrieve("src/notes.py", modes=("path",), limit=15)
            text = query.retrieve(self.task, modes=("text",), limit=15)
            empty = query.retrieve("zzzznonesuchtermxyz", limit=15)
        self.assertEqual(identifier["status"], "available")
        self.assertEqual([candidate["name"] for candidate in identifier["candidates"]],
                         ["dominant_alpha", "dominant_beta"])
        self.assertTrue(all(candidate["source"] == "graph"
                            for candidate in identifier["candidates"]))
        self.assertEqual(identifier["text_evidence"], [])
        self.assertEqual(len(identifier["graph_facts"]), 2)

        self.assertEqual(path["status"], "available")
        self.assertEqual(len(path["candidates"]), 1)
        self.assertEqual(path["candidates"][0]["file"], "src/notes.py")
        self.assertEqual(path["candidates"][0]["kind"], "File")
        self.assertIsNone(path["candidates"][0]["symbol_id"])
        self.assertEqual(path["candidates"][0]["source"], "graph")
        self.assertEqual(path["text_evidence"], [])
        self.assertEqual(path["graph_facts"], [])

        self.assertEqual(text["status"], "available")
        self.assertTrue(text["candidates"])
        self.assertTrue(all(candidate["source"] == "text"
                            for candidate in text["candidates"]))
        self.assertTrue(all(candidate["symbol_id"] is None
                            for candidate in text["candidates"]))
        self.assertTrue(all(candidate["text_windows"]
                            for candidate in text["candidates"]))
        self.assertEqual(text["graph_facts"], [])
        self.assertTrue(text["text_evidence"])

        self.assertEqual(empty["status"], "empty")
        self.assertEqual(empty["candidates"], [])
        self.assertEqual(empty["fusion_stats"]["units_total"], 0)
        self.assertEqual(empty["fusion_stats"]["units_final"], 0)

    def test_pl03_and_pl02_consume_diverse_candidates(self) -> None:
        with GraphQuery(self.database) as query:
            retrieval = query.retrieve(
                self.task, identifiers=self.identifiers,
                modes=("identifier", "text"), limit=5)
            assembled = query.assemble_context(retrieval["candidates"], 10000)
            composite = query.composite_query(
                self.task, query_type="task", candidate_limit=5,
                context_budget=10000)
            again = query.composite_query(
                self.task, query_type="task", candidate_limit=5,
                context_budget=10000)
        self.assertEqual(assembled["status"], "available")
        self.assertEqual(len(assembled["units"]), 5)
        self.assertLessEqual(assembled["serialized_bytes"], 10000)
        self.assertEqual(composite["status"], retrieval["status"])
        self.assertLessEqual(len(composite["candidates"]), 5)
        self.assertLessEqual(composite["budget"]["serialized_bytes"], 10000)
        self.assertEqual(serialize(composite), serialize(again))


if __name__ == "__main__":
    unittest.main()
