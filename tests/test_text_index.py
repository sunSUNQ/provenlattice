"""PL-01 text index contract tests (determinism, incremental, invalidation)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from provenlattice.text_index import TextIndex

HUB_SRC = (
    "def hub(x):\n"
    + "".join(f"    c{index:02d}(x)\n" for index in range(14))
    + "\n"
    + "".join(f"def c{index:02d}(x):\n    return x\n\n" for index in range(14))
)

OTHER_SRC = """def process_buffer(x):
    # make the stable output buffer mode work here
    return x + RETURN_ERROR
"""


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def serialize(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha(path: Path) -> str:
    import hashlib
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TextIndexTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "repo"
        write(self.root / "src" / "hub.py", HUB_SRC)
        write(self.root / "src" / "io.py", OTHER_SRC)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def files(self) -> list[tuple[str, str]]:
        return sorted((str(p.relative_to(self.root)).replace("\\", "/"), sha(p))
                      for p in self.root.rglob("*") if p.is_file())

    def test_build_is_deterministic(self) -> None:
        first = TextIndex()
        first.build(self.root, self.files())
        second = TextIndex()
        second.build(self.root, self.files())
        self.assertEqual(first.fingerprint, second.fingerprint)
        self.assertEqual(first.version, second.version)
        self.assertEqual(first.n, second.n)
        self.assertEqual(first.avgdl, second.avgdl)
        self.assertEqual(serialize(dict(first.df)), serialize(dict(second.df)))
        q_terms = ["hub", "process", "buffer", "stable"]
        self.assertEqual(first.search(q_terms), second.search(q_terms))

    def test_search_ranking_is_deterministic_score_desc_path_asc(self) -> None:
        index = TextIndex()
        index.build(self.root, self.files())
        ranked, scores, _ = index.search(["buffer", "stable"])
        self.assertTrue(ranked)
        self.assertEqual(ranked, sorted(ranked))
        for first, second in zip(ranked, ranked[1:]):
            self.assertGreaterEqual(scores[first], scores[second])

    def test_incremental_update_add_modify_delete(self) -> None:
        index = TextIndex()
        index.build(self.root, self.files())
        baseline = index.version
        # add
        write(self.root / "src" / "new.py", "def fresh_thing(x):\n    return x\n")
        ledger = index.update(self.root, self.files())
        self.assertEqual(ledger["added"], ["src/new.py"])
        self.assertEqual(ledger["modified"], [])
        self.assertIn("src/new.py", index.docs)
        self.assertNotEqual(index.version, baseline)
        after_add = index.version
        # modify
        write(self.root / "src" / "new.py",
              "def fresh_thing(x):\n    return x + 1\n")
        ledger = index.update(self.root, self.files())
        self.assertEqual(ledger["modified"], ["src/new.py"])
        self.assertNotEqual(index.version, after_add)
        after_modify = index.version
        # delete
        (self.root / "src" / "new.py").unlink()
        ledger = index.update(self.root, self.files())
        self.assertEqual(ledger["removed"], ["src/new.py"])
        self.assertNotIn("src/new.py", index.docs)
        self.assertNotEqual(index.version, after_modify)

    def test_update_is_idempotent_when_unchanged(self) -> None:
        index = TextIndex()
        index.build(self.root, self.files())
        ledger = index.update(self.root, self.files())
        self.assertEqual(ledger["added"], [])
        self.assertEqual(ledger["modified"], [])
        self.assertEqual(ledger["removed"], [])
        self.assertEqual(ledger["unchanged"], len(self.files()))

    def test_is_fresh_detects_invalidation(self) -> None:
        index = TextIndex()
        index.build(self.root, self.files())
        self.assertTrue(index.is_fresh(self.files()))
        write(self.root / "src" / "extra.py", "def extra(x):\n    return x\n")
        self.assertFalse(index.is_fresh(self.files()))
        index.update(self.root, self.files())
        self.assertTrue(index.is_fresh(self.files()))

    def test_version_changes_on_rename(self) -> None:
        index = TextIndex()
        index.build(self.root, self.files())
        before = index.version
        write(self.root / "src" / "renamed.py", OTHER_SRC)
        (self.root / "src" / "io.py").unlink()
        index.update(self.root, self.files())
        self.assertIn("src/renamed.py", index.docs)
        self.assertNotIn("src/io.py", index.docs)
        self.assertNotEqual(index.version, before)

    def test_line_windows_are_bounded_13_lines(self) -> None:
        index = TextIndex()
        index.build(self.root, self.files())
        windows = index.line_windows("src/io.py", ["buffer", "stable"])
        self.assertTrue(windows)
        for window in windows:
            self.assertLessEqual(window["end_line"] - window["start_line"] + 1, 13)
            self.assertTrue(window["lines"])
            for line in window["lines"]:
                self.assertIn("n", line)
                self.assertIn("text", line)

    def test_line_hits_weights_whole_token_over_substring(self) -> None:
        from provenlattice.text_index import line_hits
        hits, weight = line_hits("make the stable output buffer mode work", ["buffer"])
        self.assertGreater(hits, 0)
        # substring match scores lower than a whole-token match
        weak = line_hits("make the stabler output", ["stable"])
        strong = line_hits("stable output", ["stable"])
        self.assertEqual(strong[1], 1.0)
        self.assertLess(weak[1], strong[1])

    def test_negative_absent_term_never_ranks(self) -> None:
        index = TextIndex()
        index.build(self.root, self.files())
        ranked, scores, _ = index.search(["zzzz_absent_term"])
        self.assertEqual(ranked, [])
        self.assertEqual(scores, {})

    def test_empty_index_search(self) -> None:
        index = TextIndex()
        index.build(self.root, [])
        self.assertEqual(index.n, 0)
        self.assertEqual(index.search(["hub"]), ([], {}, {}))


if __name__ == "__main__":
    unittest.main()
