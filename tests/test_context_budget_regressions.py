"""PL-03 A1 defect-fix permanent regressions (R1-R6).

Maps one-to-one to the independent-review CHANGES_REQUIRED findings on
bde9af9b (issue-pilot#230 review, comment 8149581791).  Every test in this
file FAILED on bde9af9b and passes after the R1-R6 fix.

R1 final budget strictness ........ test_r1_*
R2 next_record_minimum accuracy ... test_r2_*
R3 shared-slice state consistency . test_r3_*
R4 original source byte offsets ... test_r4_*
R5 cursor input binding ........... test_r5_*
R6 same-name symbol continuation .. test_r6_*
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from provenlattice.cli import build_parser, run
from provenlattice.context_budget import (
    STATUS_AVAILABLE,
    STATUS_BUDGET_FORCED_MINIMAL,
    STATUS_BUDGET_INSUFFICIENT,
    STATUS_EMPTY,
    assemble_context,
    canonical_bytes,
    canonical_serialize,
)
from provenlattice.graph import full_index
from provenlattice.query import GraphQuery

IO_SRC = (
    "RETURN_ERROR = 3\n"
    "# make the stable output buffer mode work here\n"
    "def make_stable(x):\n"
    "    return x + RETURN_ERROR\n"
)
HUB_SRC = (
    "def hub(x):\n"
    "    return make_stable(x)\n"
    "\n"
    "\n"
    "def process_buffer(x):\n"
    "    return x\n"
)


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def make_std_root(tmp: Path) -> Path:
    root = tmp / "repo"
    write(root / "src" / "io.py", IO_SRC)
    write(root / "src" / "hub.py", HUB_SRC)
    return root


def std2() -> list[dict]:
    return [
        {"name": "make_stable", "kind": "Function", "file": "src/io.py",
         "start_line": 3, "end_line": 4, "symbol_id": "symbol:aa",
         "source": "graph", "rank": 1, "entry_source": ["c0_exact"]},
        {"name": "hub", "kind": "Function", "file": "src/hub.py",
         "start_line": 1, "end_line": 2, "symbol_id": "symbol:bb",
         "source": "graph", "rank": 2, "entry_source": ["derived_camel"]},
    ]


def std3() -> list[dict]:
    return std2() + [
        {"name": "io.py", "kind": "File", "file": "src/io.py",
         "start_line": 1, "end_line": 1, "symbol_id": None,
         "source": "text", "rank": 3, "entry_source": ["bm25"],
         "text_windows": [{"start_line": 2, "end_line": 2,
                           "lines": [{"n": 2,
                                      "text": "# make the stable output buffer mode work here"}]}]},
    ]


def many_candidates(n: int) -> list[dict]:
    many = [{"name": "make_stable", "kind": "Function", "file": "src/io.py",
             "start_line": 3, "end_line": 4, "symbol_id": "symbol:aa",
             "source": "graph", "rank": 1, "entry_source": ["c0_exact"]}]
    for index in range(1, n + 1):
        many.append({"name": f"hub_{index:02d}", "kind": "Function",
                     "file": "src/hub.py", "start_line": 1, "end_line": 2,
                     "symbol_id": f"symbol:b{index:02d}", "source": "graph",
                     "rank": 1 + index, "entry_source": ["derived_camel"]})
    return many


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = make_std_root(Path(self.temp.name))

    def tearDown(self) -> None:
        self.temp.cleanup()

    # -- shared invariant assertions ---------------------------------------------

    def assert_envelope_invariants(self, result: dict) -> None:
        self.assertEqual(result["serialized_bytes"], canonical_bytes(result),
                         "serialized_bytes != canonical bytes")
        self.assertEqual(result["budget"]["serialized_bytes"],
                         result["serialized_bytes"])
        exception = result["budget"]["exception"]
        if exception is not None:
            self.assertEqual(exception["serialized_bytes"],
                             result["serialized_bytes"])
        self.assertEqual(len(result["omitted_by_budget"]),
                         result["truncation"]["omitted_by_budget"]["returned"])
        self.assertEqual(result["truncation"]["omitted_by_budget"]["total"],
                         result["omitted_by_budget_count"])
        cursor = result["continuation"]["cursor"]
        if cursor is not None:
            self.assertEqual(cursor["offset"], result["truncation"]["next_offset"])
        if result["status"] == STATUS_BUDGET_INSUFFICIENT:
            self.assertFalse(result["budget"]["budget_satisfied"])
            self.assertIsNotNone(exception)
        else:
            self.assertTrue(result["budget"]["budget_satisfied"],
                            "non-insufficient without budget_satisfied")
            self.assertIsNone(exception)
            self.assertLessEqual(
                result["serialized_bytes"], result["budget"]["requested_bytes"],
                f"R1 strictness broken at budget {result['budget']['requested_bytes']}")
        # slice pool consistency
        pool = set(result["slices"])
        unit_ids: set[str] = set()
        for unit in result["units"]:
            status = unit["slices_status"]
            self.assertIn(status, {"included", "omitted_by_budget", "unavailable"})
            if status == "included":
                self.assertTrue(unit["slices"],
                                "R3: slices_status=included without slices")
            else:
                self.assertEqual(unit["slices"], [],
                                 "R3: non-included unit carries slices")
            unit_ids |= set(unit["slices"])
        self.assertEqual(pool, unit_ids, "R3: dangling or unreferenced slice ids")


class R1BudgetStrictnessTests(_Base):
    """R1: normal-path responses never exceed the requested budget."""

    def test_r1_std2_single_omitted_1333_1334_1335(self) -> None:
        # the reviewer-reproduced single-omitted-record boundary
        for budget in list(range(1320, 1350)) + [1333, 1334, 1335]:
            result = assemble_context(std2(), budget, repo_root=self.root)
            self.assert_envelope_invariants(result)

    def test_r1_std2_dense_sweep(self) -> None:
        for budget in range(950, 1420):
            result = assemble_context(std2(), budget, repo_root=self.root)
            self.assert_envelope_invariants(result)

    def test_r1_std3_dense_sweep_pages_and_digit_span(self) -> None:
        for budget in range(950, 1300):
            result = assemble_context(std3(), budget, repo_root=self.root)
            self.assert_envelope_invariants(result)

    def test_r1_many_pages_middle_last_and_cursor_transitions(self) -> None:
        cands = many_candidates(8)
        for budget in list(range(900, 3000, 10)) + list(range(1600, 1800)):
            result = assemble_context(cands, budget, repo_root=self.root)
            self.assert_envelope_invariants(result)

    def test_r1_mlr_boundary_around_minimum_legal(self) -> None:
        sample = assemble_context(std3(), 6000, repo_root=self.root)
        mlr = sample["budget"]["minimum_legal_bytes"]
        for budget in range(mlr - 6, mlr + 6):
            result = assemble_context(std3(), budget, repo_root=self.root)
            self.assert_envelope_invariants(result)

    def test_r1_cursor_resume_pages_never_exceed(self) -> None:
        cands = many_candidates(8)
        budget = None
        for probe in range(1200, 4000, 25):
            r = assemble_context(cands, probe, repo_root=self.root)
            if r["omitted_by_budget"] and r["continuation"]["cursor"]:
                budget = probe
                break
        self.assertIsNotNone(budget)
        page = assemble_context(cands, budget, repo_root=self.root)
        guard = 0
        while guard < 20:
            guard += 1
            self.assert_envelope_invariants(page)
            cursor = page["continuation"]["cursor"]
            if cursor is None:
                break
            page = assemble_context(cands, budget, repo_root=self.root,
                                    omitted_cursor=cursor)


class R2NextRecordMinimumTests(_Base):
    """R2: next_record_minimum_bytes must let the BLOCKED TARGET be obtained.

    R3 留痕：按第三轮合同（第二轮回审 Task B/C）将 round-2 的弱判据（“fresh 首页
    >=1 条任意记录”）更新为**目标身份强验收**：在提示预算下重新查询并完整合法
    分页后，原阻塞目标（stall 偏移处的 omitted 候选身份）必须实际可得（完整单元
    或省略页）；不得仅凭首页任意记录判定成功。
    """

    def _deliverable(self, cands: list[dict], budget: int,
                     omitted_cursor: dict | None = None) -> dict:
        return assemble_context(cands, budget, repo_root=self.root,
                                omitted_cursor=omitted_cursor)

    def _walk(self, cands: list[dict], budget: int) -> dict:
        page = self._deliverable(cands, budget)
        units = [u["nav"]["name"] for u in page["units"]]
        names: list[str] = []
        sizes = [page["serialized_bytes"]]
        guard = 0
        while guard < 40:
            guard += 1
            names.extend(e["identity"]["name"] for e in page["omitted_by_budget"])
            cursor = page["continuation"]["cursor"]
            if cursor is None:
                break
            page = self._deliverable(cands, budget, cursor)
            sizes.append(page["serialized_bytes"])
        stalled = (page["omitted_by_budget"] == []
                   and page["continuation"].get("next_record_minimum_bytes") is not None)
        return {"all_names": set(units) | set(names), "units": units,
                "sizes": sizes, "stalled": stalled,
                "tail_nrm": page["continuation"].get("next_record_minimum_bytes")}

    def _stall_target(self, cands: list[dict], budget: int) -> tuple[int | None, str | None]:
        """Follow the walk to the first zero-progress tail: (nrm, blocked target)."""
        page = self._deliverable(cands, budget)
        guard = 0
        while guard < 40:
            guard += 1
            if (page["omitted_by_budget"] == []
                    and page["continuation"].get("next_record_minimum_bytes") is not None):
                kept = {u["nav"]["name"] for u in page["units"]}
                omitted_names = [c["name"] for c in cands
                                 if c["name"] not in kept and c.get("rank") != 1]
                offset = page["truncation"].get("next_offset") or 0
                target = omitted_names[offset] if offset < len(omitted_names) else None
                return page["continuation"]["next_record_minimum_bytes"], target
            cursor = page["continuation"]["cursor"]
            if cursor is None:
                return None, None
            page = self._deliverable(cands, budget, cursor)
        raise AssertionError("walk guard exceeded")

    def _assert_target_obtainable(self, cands: list[dict], budget: int) -> int | None:
        nxt, target = self._stall_target(cands, budget)
        if nxt is None:
            return None
        self.assertIsNotNone(target)
        result = self._walk(cands, nxt)
        self.assertIn(target, result["all_names"],
                      f"R2: hint {nxt} (from budget {budget}) does not obtain the blocked "
                      f"target {target!r}")
        for size in result["sizes"]:
            self.assertLessEqual(size, nxt)
        self.assertLess(result["sizes"].__len__(), 40)
        return nxt

    def test_r2_std3_1000_chain_one_hop(self) -> None:
        cands = std3()
        first = self._deliverable(cands, 1000)
        self.assertEqual(first["omitted_by_budget"], [])
        self.assertIsNotNone(first["continuation"]["next_record_minimum_bytes"])
        self._assert_target_obtainable(cands, 1000)

    def test_r2_std2_900_chain_one_hop(self) -> None:
        cands = std2()
        first = self._deliverable(cands, 900)
        self.assertIsNotNone(first["continuation"]["next_record_minimum_bytes"])
        self._assert_target_obtainable(cands, 900)

    def test_r2_sweep_std2_std3_many9_one_hop(self) -> None:
        checked = 0
        for name, cands in (("std2", std2()), ("std3", std3()),
                            ("many9", many_candidates(8))):
            for budget in range(900, 2600, 11):
                nxt = self._assert_target_obtainable(cands, budget)
                if nxt is not None:
                    checked += 1
        self.assertGreater(checked, 20)

    def test_r2_insufficient_path_one_hop(self) -> None:
        cands = std3()
        floor = self._deliverable(cands, 0)
        self.assertEqual(floor["status"], STATUS_BUDGET_INSUFFICIENT)
        nxt = floor["continuation"]["next_record_minimum_bytes"]
        self.assertIsNotNone(nxt)
        target = next(c["name"] for c in cands if c["rank"] != 1)
        result = self._walk(cands, nxt)
        self.assertIn(target, result["all_names"])
        self.assertLessEqual(max(result["sizes"]), nxt)

    def test_r2_minimality_bruteforce_std2(self) -> None:
        cands = std2()
        nxt, target = self._stall_target(cands, 900)
        self.assertIsNotNone(nxt)
        self.assertIsNotNone(target)
        # strong brute force: no smaller budget may obtain the blocked target
        for budget in range(900, nxt):
            self.assertNotIn(target, self._walk(cands, budget)["all_names"],
                             f"budget {budget} < {nxt} already obtains {target}")
        self.assertIn(target, self._walk(cands, nxt)["all_names"])

    def test_r2_minimality_bruteforce_std3(self) -> None:
        cands = std3()
        nxt, target = self._stall_target(cands, 900)
        self.assertIsNotNone(nxt)
        self.assertIsNotNone(target)
        for budget in range(900, nxt):
            self.assertNotIn(target, self._walk(cands, budget)["all_names"],
                             f"budget {budget} < {nxt} already obtains {target}")
        self.assertIn(target, self._walk(cands, nxt)["all_names"])

    def test_r2_partial_pagination_next_minimum(self) -> None:
        # make the later omitted record (hub_08 at input index 8) large so a
        # cursor page at offset 1 can hit zero-progress
        cands = many_candidates(8)
        cands[8]["name"] = "hub_long_" + "x" * 240
        found = None
        for budget in range(1200, 3400, 7):
            page = self._deliverable(cands, budget)
            guard = 0
            while guard < 12 and page["continuation"]["cursor"]:
                guard += 1
                cur = page["continuation"]["cursor"]
                next_page = self._deliverable(cands, budget, cur)
                nxt = next_page["continuation"].get("next_record_minimum_bytes")
                if next_page["omitted_by_budget"] == [] and nxt is not None:
                    found = (budget, cur, next_page)
                    break
                page = next_page
            if found is not None:
                break
        self.assertIsNotNone(found, "no partial-pagination zero-progress state")
        budget, cursor, page2 = found
        target = (page2["truncation"].get("next_offset") is not None
                  # the blocked record is the long one at the tail offset 7
                  and "hub_long_" + "x" * 240)
        nxt = page2["continuation"]["next_record_minimum_bytes"]
        # a budget change invalidates the old cursor (digest binds the budget)
        if nxt != budget:
            with self.assertRaises(ValueError):
                assemble_context(cands, nxt, repo_root=self.root,
                                 omitted_cursor=cursor)
        # strong: fresh re-issue at the stated minimum obtains the blocked target
        fresh = self._walk(cands, nxt)
        self.assertIn(target, fresh["all_names"])
        self.assertLessEqual(max(fresh["sizes"]), nxt)


class R3SharedSliceConsistencyTests(_Base):
    """R3: slices_status/slices/omitted_slice_count/dedup stay consistent."""

    def _full_slice_map(self, cands: list[dict], primaries: tuple = ()) -> dict:
        full = assemble_context(cands, 1_000_000, repo_root=self.root,
                                primary_identities=primaries)
        return {unit["nav"]["symbol_id"] or unit["nav"]["name"]: list(unit["slices"])
                for unit in full["units"]}

    def _scan(self, cands: list[dict], primaries: tuple, lo: int, hi: int,
              step: int = 5) -> int:
        full_map = self._full_slice_map(cands, primaries)
        primary_ids = {"symbol:aa"} | set(primaries)
        checked = 0
        for budget in range(lo, hi, step):
            result = assemble_context(cands, budget, repo_root=self.root,
                                      primary_identities=primaries)
            self.assert_envelope_invariants(result)
            checked += 1
            # primaries never enter the candidate omission list
            for entry in result["omitted_by_budget"]:
                self.assertNotIn(entry["identity"]["symbol_id"], primary_ids)
            # omitted_slice_count = unique dropped slice ids of kept candidates
            pool = set(result["slices"])
            expected: set[str] = set()
            for unit in result["units"]:
                key = unit["nav"]["symbol_id"] or unit["nav"]["name"]
                expected |= set(full_map[key]) - pool
            self.assertEqual(result["omitted_slice_count"], len(expected),
                             f"omitted_slice_count mismatch at budget {budget}")
            # dedup_slice_count is independent of omission counts
            all_ids = [sid for ids in full_map.values() for sid in ids]
            self.assertEqual(result["dedup_slice_count"],
                             len(all_ids) - len(set(all_ids)))
        return checked

    def test_r3_two_primaries_shared_slice(self) -> None:
        cands = [
            {"name": "make_stable", "kind": "Function", "file": "src/io.py",
             "start_line": 3, "end_line": 4, "symbol_id": "symbol:aa",
             "source": "graph", "rank": 1},
            {"name": "make_stable_alias", "kind": "Function", "file": "src/io.py",
             "start_line": 3, "end_line": 4, "symbol_id": "symbol:bb",
             "source": "graph", "rank": 2},
            {"name": "hub", "kind": "Function", "file": "src/hub.py",
             "start_line": 1, "end_line": 2, "symbol_id": "symbol:cc",
             "source": "graph", "rank": 3},
        ]
        floor = assemble_context(cands, 0, repo_root=self.root,
                                 primary_identities=("symbol:bb",))
        mlr = floor["budget"]["minimum_legal_bytes"]
        checked = self._scan(cands, ("symbol:bb",), mlr, mlr + 400)
        self.assertGreater(checked, 30)

    def test_r3_three_primaries_shared_slice(self) -> None:
        cands = [
            {"name": "p1", "kind": "Function", "file": "src/io.py",
             "start_line": 3, "end_line": 4, "symbol_id": "symbol:aa",
             "source": "graph", "rank": 1},
            {"name": "p2", "kind": "Function", "file": "src/io.py",
             "start_line": 3, "end_line": 4, "symbol_id": "symbol:bb",
             "source": "graph", "rank": 2},
            {"name": "p3", "kind": "Function", "file": "src/io.py",
             "start_line": 3, "end_line": 4, "symbol_id": "symbol:cc",
             "source": "graph", "rank": 3},
            {"name": "hub", "kind": "Function", "file": "src/hub.py",
             "start_line": 1, "end_line": 2, "symbol_id": "symbol:dd",
             "source": "graph", "rank": 4},
        ]
        pinned = ("symbol:bb", "symbol:cc")
        floor = assemble_context(cands, 0, repo_root=self.root,
                                 primary_identities=pinned)
        mlr = floor["budget"]["minimum_legal_bytes"]
        self._scan(cands, pinned, mlr, mlr + 300)

    def test_r3_primary_and_non_primary_share_slice(self) -> None:
        cands = [
            {"name": "make_stable", "kind": "Function", "file": "src/io.py",
             "start_line": 3, "end_line": 4, "symbol_id": "symbol:aa",
             "source": "graph", "rank": 1},
            {"name": "hub_alias", "kind": "Function", "file": "src/io.py",
             "start_line": 3, "end_line": 4, "symbol_id": "symbol:bb",
             "source": "graph", "rank": 2},
        ]
        floor = assemble_context(cands, 0, repo_root=self.root)
        mlr = floor["budget"]["minimum_legal_bytes"]
        self._scan(cands, (), mlr, mlr + 300)

    def test_r3_partial_share_partial_independent(self) -> None:
        cands = [
            {"name": "p1", "kind": "Function", "file": "src/io.py",
             "start_line": 3, "end_line": 4, "symbol_id": "symbol:aa",
             "source": "graph", "rank": 1},
            {"name": "p2", "kind": "Function", "file": "src/io.py",
             "start_line": 3, "end_line": 4, "symbol_id": "symbol:bb",
             "source": "graph", "rank": 2},
            {"name": "p3", "kind": "Function", "file": "src/hub.py",
             "start_line": 1, "end_line": 2, "symbol_id": "symbol:cc",
             "source": "graph", "rank": 3},
        ]
        pinned = ("symbol:bb", "symbol:cc")
        floor = assemble_context(cands, 0, repo_root=self.root,
                                 primary_identities=pinned)
        mlr = floor["budget"]["minimum_legal_bytes"]
        self._scan(cands, pinned, mlr, mlr + 400)

    def test_r3_same_position_different_content(self) -> None:
        cands = [
            {"name": "make_stable", "kind": "Function", "file": "src/io.py",
             "start_line": 3, "end_line": 4, "symbol_id": "symbol:aa",
             "source": "graph", "rank": 1},
            {"name": "custom", "kind": "Function", "file": "src/io.py",
             "start_line": 3, "end_line": 4, "symbol_id": "symbol:bb",
             "source": "graph", "rank": 2,
             "text_windows": [{"start_line": 3, "end_line": 4,
                               "lines": [{"n": 3, "text": "def make_stable(y):  # different"},
                                         {"n": 4, "text": "    return y"}]}]},
        ]
        pinned = ("symbol:bb",)
        floor = assemble_context(cands, 0, repo_root=self.root,
                                 primary_identities=pinned)
        mlr = floor["budget"]["minimum_legal_bytes"]
        self._scan(cands, pinned, mlr, mlr + 500)

    def test_r3_unavailable_source_never_counted_as_budget_omission(self) -> None:
        cands = [
            {"name": "make_stable", "kind": "Function", "file": "src/missing.py",
             "start_line": 1, "end_line": 2, "symbol_id": "symbol:aa",
             "source": "graph", "rank": 1},
        ]
        result = assemble_context(cands, 6000, repo_root=self.root)
        self.assertEqual(result["units"][0]["slices_status"], "unavailable")
        self.assertEqual(result["omitted_slice_count"], 0)
        self.assert_envelope_invariants(result)


def _gt(raw: bytes, start_line: int, end_line: int):
    """Ground truth: original-file UTF-8 byte offsets (start inclusive, end
    exclusive, last line's terminator excluded, internal newlines keep their
    original width)."""
    parts = raw.split(b"\n")
    if parts and parts[-1] == b"":
        parts.pop()
    starts = []
    offset = 0
    for part in parts:
        starts.append(offset)
        offset += len(part) + 1
    contents = [part[:-1] if part.endswith(b"\r") else part for part in parts]
    return (starts[start_line - 1],
            starts[end_line - 1] + len(contents[end_line - 1]),
            [content.decode("utf-8", "replace")
             for content in contents[start_line - 1:end_line]])


class R4ByteOffsetFidelityTests(_Base):
    """R4: start_byte/end_byte are original-file byte coordinates."""

    CASES = [
        ("lf_basic", b"def a(x):\n    return x\n", 1, 2),
        ("lf_empty_first_second", b"\nabc\n", 2, 2),
        ("crlf_second_line", b"abc\r\nxyz\r\n", 2, 2),
        ("crlf_first_line", b"abc\r\nxyz\r\n", 1, 1),
        ("crlf_full", b"abc\r\nxyz\r\n", 1, 2),
        ("lf_empty_first_line", b"\n\ndef a(x):\n    return x\n", 1, 4),
        ("lf_empty_first_line_body", b"\n\ndef a(x):\n    return x\n", 3, 4),
        ("lf_consecutive_blanks", b"def a(x):\n\n\n\n    return x\n", 1, 5),
        ("lf_multiline", b"def a(x):\n    y = x + 1\n    z = y * 2\n    return z\n", 1, 4),
        ("lf_no_trailing_newline", b"def a(x):\n    return x", 1, 2),
        ("lf_last_line", b"def a(x):\n    return x\n", 2, 2),
        ("crlf_blanks", b"\r\n\r\ndef a(x):\r\n    return x\r\n", 3, 4),
        ("crlf_multibyte", "def 函数(x):\r\n    # 稳定输出缓冲区\r\n    return x\r\n".encode("utf-8"), 1, 3),
        ("multibyte_zh", "def 函数(x):\n    # 稳定输出缓冲区\n    return x\n".encode("utf-8"), 1, 3),
        ("mixed_newlines", b"a\r\nb\nc\r\nd\n", 1, 4),
        ("mixed_newlines_mid", b"a\r\nb\nc\r\nd\n", 2, 3),
        ("crlf_no_trailing_newline", b"abc\r\nxyz", 1, 2),
    ]

    def test_r4_master_explicit_cases(self) -> None:
        # b"\nabc\n" line 2 -> [1,4) ; b"abc\r\nxyz\r\n" line 2 -> [5,8)
        for raw, start_line, end_line, expected in (
                (b"\nabc\n", 2, 2, (1, 4)),
                (b"abc\r\nxyz\r\n", 2, 2, (5, 8))):
            root = Path(self.temp.name) / f"repo_{start_line}_{len(raw)}"
            rel = "src/t.py"
            write(root / rel, "")
            (root / rel).write_bytes(raw)
            cands = [{"name": "t", "kind": "Function", "file": rel,
                      "start_line": start_line, "end_line": end_line,
                      "symbol_id": "symbol:t", "source": "graph", "rank": 1}]
            result = assemble_context(cands, 6000, repo_root=root)
            sl = list(result["slices"].values())[0]
            self.assertEqual((sl["start_byte"], sl["end_byte"]), expected)
            self.assertEqual(raw[sl["start_byte"]:sl["end_byte"]],
                             b"abc" if start_line == 2 and len(raw) == 5 else b"xyz")

    def test_r4_table_driven_original_byte_coordinates(self) -> None:
        for name, raw, start_line, end_line in self.CASES:
            root = Path(self.temp.name) / f"r4_{name}"
            rel = "src/t.py"
            root.mkdir(parents=True, exist_ok=True)
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_bytes(raw)
            cands = [{"name": "t", "kind": "Function", "file": rel,
                      "start_line": start_line, "end_line": end_line,
                      "symbol_id": "symbol:t", "source": "graph", "rank": 1}]
            result = assemble_context(cands, 6000, repo_root=root)
            self.assertTrue(result["slices"], f"{name}: no slice produced")
            sl = list(result["slices"].values())[0]
            gt_start, gt_end, gt_lines = _gt(raw, start_line, end_line)
            self.assertEqual((sl["start_byte"], sl["end_byte"]),
                             (gt_start, gt_end), f"{name}: byte coordinates")
            self.assertEqual([line["text"] for line in sl["lines"]],
                             gt_lines, f"{name}: delivered line content")
            # the raw range corresponds to the delivered lines (original
            # newline widths preserved; normalized text equals delivered)
            raw_range = raw[sl["start_byte"]:sl["end_byte"]]
            normalized = raw_range.replace(b"\r\n", b"\n").replace(
                b"\r", b"\n")
            self.assertEqual(normalized.decode("utf-8"),
                             "\n".join(gt_lines), f"{name}: raw range content")
            # last-line terminator excluded: end points at a terminator or EOF
            self.assertIn(raw[sl["end_byte"]:sl["end_byte"] + 1],
                          (b"", b"\n", b"\r"), f"{name}: end semantics")

    def test_r4_unreadable_and_invalid_ranges(self) -> None:
        for name, cand in (
            ("missing", {"file": "src/nope.py", "start_line": 1, "end_line": 2}),
            ("invalid_range", {"file": "src/io.py", "start_line": 5, "end_line": 2}),
            ("beyond_eof", {"file": "src/io.py", "start_line": 90, "end_line": 95}),
        ):
            c = {"name": "t", "kind": "Function", "symbol_id": "symbol:t",
                 "source": "graph", "rank": 1, **cand}
            result = assemble_context([c], 6000, repo_root=self.root)
            self.assertEqual(result["units"][0]["slices_status"], "unavailable",
                             name)
            self.assertEqual(result["slices"], {})
            self.assertEqual(result["omitted_slice_count"], 0)


class R5CursorBindingTests(_Base):
    """R5: the cursor digest binds every assembly-affecting input."""

    def _first_paged(self, cands: list[dict], root: Path,
                     snapshot: str = "snap-1") -> tuple[int, dict]:
        for budget in range(1500, 4000, 25):
            r = assemble_context(cands, budget, repo_root=root, snapshot=snapshot)
            if r["omitted_by_budget"] and r["continuation"]["cursor"]:
                return budget, r
        raise AssertionError("no paginated budget")

    def _expect_reject(self, cands: list[dict], budget: int, cursor: dict,
                       *, root: Path | None = None, **kw) -> None:
        with self.assertRaises(ValueError):
            assemble_context(cands, budget, repo_root=root or self.root,
                             snapshot="snap-1", omitted_cursor=cursor, **kw)

    def test_r5_variants_rejected_with_old_cursor(self) -> None:
        cands = many_candidates(8)
        budget, base = self._first_paged(cands, self.root)
        cursor = base["continuation"]["cursor"]

        cases = {}
        # text_windows content change (using a windowed candidate fixture)
        windowed = many_candidates(4) + [
            {"name": "io.py", "kind": "File", "file": "src/io.py",
             "start_line": 1, "end_line": 1, "symbol_id": None,
             "source": "text", "rank": 10, "entry_source": ["bm25"],
             "text_windows": [{"start_line": 2, "end_line": 2,
                               "lines": [{"n": 2, "text": "# window text A"}]}]}]
        wb, wbase = self._first_paged(windowed, self.root, snapshot="snap-1")
        wcursor = wbase["continuation"]["cursor"]
        changed = json.loads(json.dumps(windowed))
        changed[-1]["text_windows"][0]["lines"][0]["text"] = "# window text B"
        with self.assertRaises(ValueError):
            assemble_context(changed, wb, repo_root=self.root,
                             snapshot="snap-1", omitted_cursor=wcursor)
        changed2 = json.loads(json.dumps(windowed))
        changed2[-1]["text_windows"][0]["start_line"] = 3
        changed2[-1]["text_windows"][0]["end_line"] = 3
        with self.assertRaises(ValueError):
            assemble_context(changed2, wb, repo_root=self.root,
                             snapshot="snap-1", omitted_cursor=wcursor)

        # source content change on disk with the same snapshot parameter: the
        # change is INSIDE the sliced span (io.py lines 3-4), so the delivered
        # slice content digests change and the old cursor must be rejected
        io_path = self.root / "src" / "io.py"
        original = io_path.read_bytes()
        try:
            io_path.write_bytes(original.replace(
                b"def make_stable(x):", b"def make_stable_renamed(x):"))
            self._expect_reject(cands, budget, cursor)
        finally:
            io_path.write_bytes(original)

        # entry_source change
        cands_entry = json.loads(json.dumps(cands))
        cands_entry[0]["entry_source"] = ["changed_entry_source"]
        self._expect_reject(cands_entry, budget, cursor)

        # definition_flags change
        self._expect_reject(cands, budget, cursor,
                            definition_flags={"symbol:aa": True})

        # primary_identities change
        self._expect_reject(cands, budget, cursor,
                            primary_identities=("symbol:b01",))

        # candidate identity / order change
        cands_name = json.loads(json.dumps(cands))
        cands_name[1]["name"] = "renamed_candidate"
        self._expect_reject(cands_name, budget, cursor)
        cands_order = json.loads(json.dumps(cands))
        cands_order[1], cands_order[2] = cands_order[2], cands_order[1]
        self._expect_reject(cands_order, budget, cursor)

        # budget / snapshot change
        with self.assertRaises(ValueError):
            assemble_context(cands, budget + 1, repo_root=self.root,
                             snapshot="snap-1", omitted_cursor=cursor)
        with self.assertRaises(ValueError):
            assemble_context(cands, budget, repo_root=self.root,
                             snapshot="snap-2", omitted_cursor=cursor)

        # controls: frozen inputs -> accepted and identical digest
        again = assemble_context(cands, budget, repo_root=self.root,
                                 snapshot="snap-1", omitted_cursor=cursor)
        self.assertEqual(again["status"], STATUS_AVAILABLE)

    def test_r5_frozen_inputs_digest_stable_and_walk_complete(self) -> None:
        cands = many_candidates(8)
        budget, first = self._first_paged(cands, self.root)
        again = assemble_context(cands, budget, repo_root=self.root,
                                 snapshot="snap-1")
        self.assertEqual(canonical_serialize(first), canonical_serialize(again))
        seen: list[str] = []
        page = first
        guard = 0
        while True:
            guard += 1
            self.assertLessEqual(guard, 20)
            seen.extend(entry["identity"]["name"]
                        for entry in page["omitted_by_budget"])
            cursor = page["continuation"]["cursor"]
            if cursor is None:
                break
            page = assemble_context(cands, budget, repo_root=self.root,
                                    snapshot="snap-1", omitted_cursor=cursor)
        self.assertEqual(len(seen), first["omitted_by_budget_count"])
        self.assertEqual(len(set(seen)), len(seen))

    def test_r5_invalid_offsets_rejected(self) -> None:
        cands = many_candidates(8)
        budget, base = self._first_paged(cands, self.root)
        digest = base["continuation"]["cursor"]["input_digest"]
        for offset in (-1, 99, "zero"):
            with self.assertRaises(ValueError):
                assemble_context(cands, budget, repo_root=self.root,
                                 snapshot="snap-1",
                                 omitted_cursor={"offset": offset,
                                                 "input_digest": digest})

    def test_r5_mid_pagination_content_change_rejected(self) -> None:
        cands = many_candidates(8)
        budget, first = self._first_paged(cands, self.root)
        cursor = first["continuation"]["cursor"]
        changed = json.loads(json.dumps(cands))
        changed[1]["entry_source"] = ["changed_mid_pagination"]
        with self.assertRaises(ValueError):
            assemble_context(changed, budget, repo_root=self.root,
                             snapshot="snap-1", omitted_cursor=cursor)


class R6SameNameContinuationTests(_Base):
    """R6: symbol continuation restores the exact candidate identity."""

    def _graph_candidates(self, tmp: Path, files: dict[str, str],
                          db: Path) -> None:
        for rel, text in files.items():
            write(tmp / "repo" / rel, text)
        full_index(tmp / "repo", db)

    def _run_continuation(self, entry: dict, db: Path) -> dict:
        self.assertEqual(entry["command"], "task-context")
        parsed = build_parser().parse_args(
            ["task-context", entry["args"]["symbol"], "--database", str(db)])
        return run(parsed)

    def test_r6_same_name_two_files_restores_exact_symbol_id(self) -> None:
        tmp = Path(self.temp.name) / "r6a"
        db = Path(self.temp.name) / "r6a.db"
        self._graph_candidates(tmp, {
            "src/a_mod.py": "def same_name(x):\n    return x\n",
            "src/b_mod.py": "def same_name(x):\n    return x + 1\n"}, db)
        with GraphQuery(db) as query:
            b_row = query.storage.row(
                "SELECT id FROM nodes WHERE name='same_name' AND file_id="
                "(SELECT file_id FROM files WHERE path='src/b_mod.py')")
            a_row = query.storage.row(
                "SELECT id FROM nodes WHERE name='same_name' AND file_id="
                "(SELECT file_id FROM files WHERE path='src/a_mod.py')")
            self.assertNotEqual(b_row["id"], a_row["id"])
            cands = [{"name": "same_name", "kind": "Function",
                      "file": "src/b_mod.py", "start_line": 1, "end_line": 2,
                      "symbol_id": b_row["id"], "source": "graph", "rank": 1}]
            result = query.assemble_context(cands, 0)
        entry = result["continuation"]["entries"][0]
        self.assertEqual(entry["status"], "available")
        self.assertEqual(entry["args"]["symbol"], b_row["id"])
        outcome = self._run_continuation(entry, db)
        self.assertEqual(outcome["status"], "available")
        target = outcome["primary_targets"][0]
        self.assertEqual(target["symbol_id"], b_row["id"])
        self.assertEqual(target["file"], "src/b_mod.py")
        self.assertEqual(target["start_line"], 1)
        self.assertEqual(target["end_line"], 2)

    def test_r6_same_name_methods_two_classes_one_file(self) -> None:
        tmp = Path(self.temp.name) / "r6b"
        db = Path(self.temp.name) / "r6b.db"
        self._graph_candidates(tmp, {
            "src/classes.py":
                "class Alpha:\n    def run(self, x):\n        return x\n\n\n"
                "class Beta:\n    def run(self, x):\n        return x + 1\n"}, db)
        with GraphQuery(db) as query:
            rows = query.storage.rows(
                "SELECT id, qualified_name, start_line, end_line FROM nodes "
                "WHERE name='run' ORDER BY start_line")
            self.assertEqual(len(rows), 2)
            beta = rows[1]
            cands = [{"name": "run", "kind": "Method",
                      "file": "src/classes.py", "start_line": beta["start_line"],
                      "end_line": beta["end_line"], "symbol_id": beta["id"],
                      "source": "graph", "rank": 1}]
            result = query.assemble_context(cands, 0)
        entry = result["continuation"]["entries"][0]
        self.assertEqual(entry["args"]["symbol"], beta["id"])
        outcome = self._run_continuation(entry, db)
        target = outcome["primary_targets"][0]
        self.assertEqual(target["symbol_id"], beta["id"])
        self.assertEqual(target["start_line"], beta["start_line"])

    def test_r6_declaration_definition_separation_cpp(self) -> None:
        tmp = Path(self.temp.name) / "r6c"
        db = Path(self.temp.name) / "r6c.db"
        self._graph_candidates(tmp, {
            "src/decl.h": "int shared_impl(int x);\n",
            "src/impl.cpp": "int shared_impl(int x) { return x; }\n"}, db)
        with GraphQuery(db) as query:
            rows = query.storage.rows(
                "SELECT id, start_line, end_line, metadata FROM nodes "
                "WHERE name='shared_impl'")
            def is_definition(row):
                meta = row["metadata"]
                if isinstance(meta, str):
                    meta = json.loads(meta)
                return bool((meta or {}).get("definition"))
            definitions = [row for row in rows if is_definition(row)]
            declarations = [row for row in rows if not is_definition(row)]
            self.assertTrue(definitions and declarations,
                            f"expected decl+def nodes, got {rows}")
            definition_node = definitions[0]
            cands = [{"name": "shared_impl", "kind": "Function",
                      "file": "src/impl.cpp",
                      "start_line": definition_node["start_line"],
                      "end_line": definition_node["end_line"],
                      "symbol_id": definition_node["id"],
                      "source": "graph", "rank": 1}]
            result = query.assemble_context(cands, 0)
            self.assertIs(result["units"][0]["nav"]["definition_flag"], True)
        entry = result["continuation"]["entries"][0]
        self.assertEqual(entry["args"]["symbol"], definition_node["id"])
        outcome = self._run_continuation(entry, db)
        self.assertEqual(outcome["primary_targets"][0]["symbol_id"],
                         definition_node["id"])
        # the declaration node is also restored by its own symbol_id
        declaration_node = declarations[0]
        with GraphQuery(db) as query:
            cands = [{"name": "shared_impl", "kind": "Function",
                      "file": "src/decl.h",
                      "start_line": declaration_node["start_line"],
                      "end_line": declaration_node["end_line"],
                      "symbol_id": declaration_node["id"],
                      "source": "graph", "rank": 1}]
            result2 = query.assemble_context(cands, 0)
        entry2 = result2["continuation"]["entries"][0]
        outcome2 = self._run_continuation(entry2, db)
        self.assertEqual(outcome2["primary_targets"][0]["symbol_id"],
                         declaration_node["id"])

    def test_r6_unique_name_and_text_file_candidates(self) -> None:
        tmp = Path(self.temp.name) / "r6d"
        db = Path(self.temp.name) / "r6d.db"
        self._graph_candidates(tmp, {
            "src/io.py": IO_SRC, "src/hub.py": HUB_SRC}, db)
        with GraphQuery(db) as query:
            row = query.storage.row(
                "SELECT id FROM nodes WHERE name='make_stable'")
            cands = [{"name": "make_stable", "kind": "Function",
                      "file": "src/io.py", "start_line": 3, "end_line": 4,
                      "symbol_id": row["id"], "source": "graph", "rank": 1}]
            result = query.assemble_context(cands, 0)
            outcome = self._run_continuation(
                result["continuation"]["entries"][0], db)
            self.assertEqual(outcome["primary_targets"][0]["symbol_id"], row["id"])
            # text file candidate: retrieval path contract, no forged symbol id
            file_cands = [{"name": "io.py", "kind": "File", "file": "src/io.py",
                           "start_line": 1, "end_line": 1, "symbol_id": None,
                           "source": "text", "rank": 1,
                           "text_windows": [{"start_line": 2, "end_line": 2,
                                             "lines": [{"n": 2, "text": "# x"}]}]}]
            result_file = query.assemble_context(file_cands, 0)
        entry = result_file["continuation"]["entries"][0]
        self.assertEqual(entry["command"], "retrieval")
        self.assertEqual(entry["args"].get("task_text"), "src/io.py")
        self.assertEqual(entry["args"].get("mode"), "path")
        self.assertNotIn("symbol_id", entry["args"])
        parsed = build_parser().parse_args(
            ["retrieval", entry["args"]["task_text"], "--mode",
             entry["args"]["mode"], "--database", str(db)])
        outcome = run(parsed)
        self.assertIn("src/io.py", [c["file"] for c in outcome["candidates"]])

    def test_r6_invalid_symbol_id_expressed_unavailable(self) -> None:
        tmp = Path(self.temp.name) / "r6e"
        db = Path(self.temp.name) / "r6e.db"
        self._graph_candidates(tmp, {"src/io.py": IO_SRC, "src/hub.py": HUB_SRC},
                               db)
        cands = [{"name": "make_stable", "kind": "Function",
                  "file": "src/io.py", "start_line": 3, "end_line": 4,
                  "symbol_id": "symbol:deadbeefdeadbeef", "source": "graph",
                  "rank": 1}]
        with GraphQuery(db) as query:
            result = query.assemble_context(cands, 0)
        entry = result["continuation"]["entries"][0]
        self.assertEqual(entry["status"], "unavailable")
        self.assertNotIn("command", entry)
        # no silent substitution with another same/similar symbol
        self.assertNotIn("make_stable", json.dumps(entry, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
