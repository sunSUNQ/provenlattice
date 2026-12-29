"""PL-03 A1 round-3 final-correction permanent regressions (A01-A12).

Maps to the round-2 independent review CHANGES_REQUIRED on bb289b27
(issue-pilot#230 review comment 8170674961):

  R2 (deep-pagination blocked target):
    A01 two non-primary candidates, second with a very long name
    A02 eight non-primary candidates, eighth with a very long name
    A03 several blocked candidates of different lengths
    A04 block at a middle pagination position
    A05 block at the last page
    A06 hinted budget == current budget but target not obtainable
    A07 hinted budget < current budget but target not obtainable
    A08 after the budget change the target is delivered as a full unit
  R5 (digest binding):
    A09 slice content unchanged, preceding line length changed (byte
        coordinates changed) -> old cursor rejected
    A10 symbol_validity valid -> invalid -> old cursor rejected
    A11 symbol_validity invalid -> valid -> old cursor rejected
    A12 unrelated append at file end (effective delivery unchanged) ->
        old cursor still accepted

Strong acceptance helper (Task C): fixed target identity, re-issue at the
hinted budget, check full-delivered unit identities, then a complete legal
pagination walk, deduplicated identities, assert the target appears, assert
every page fits the budget, assert no zero-progress loop.  Small fixtures are
also cross-checked against an independent byte-wise brute force.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from provenlattice.context_budget import (
    STATUS_BUDGET_INSUFFICIENT,
    assemble_context,
    canonical_bytes,
)

IO_SRC = ("RETURN_ERROR = 3\n# make the stable output buffer mode work here\n"
          "def make_stable(x):\n    return x + RETURN_ERROR\n")
HUB_SRC = ("def hub(x):\n    return make_stable(x)\n\n\ndef process_buffer(x):\n    return x\n")


def make_std_root(tmp: Path) -> Path:
    root = tmp / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "io.py").write_text(IO_SRC, encoding="utf-8")
    (root / "src" / "hub.py").write_text(HUB_SRC, encoding="utf-8")
    return root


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


def walk(root: Path, cands: list[dict], budget: int, **kw) -> dict:
    """Complete legal pagination at ``budget`` (fresh, offset 0).

    Returns units, page entries, per-response bytes, stall info.
    """
    page = assemble_context(cands, budget, repo_root=root, **kw)
    units = [u["nav"]["name"] for u in page["units"]]
    page_names: list[str] = []
    bytes_list = [page["serialized_bytes"]]
    responses = [page]
    guard = 0
    while guard < 40:
        guard += 1
        page_names.extend(e["identity"]["name"] for e in page["omitted_by_budget"])
        cursor = page["continuation"]["cursor"]
        if cursor is None:
            break
        page = assemble_context(cands, budget, repo_root=root, omitted_cursor=cursor, **kw)
        bytes_list.append(page["serialized_bytes"])
        responses.append(page)
    tail = responses[-1]
    stalled = (len(tail["omitted_by_budget"]) == 0
               and tail["continuation"].get("next_record_minimum_bytes") is not None)
    return {"units": units, "pages": page_names, "all_names": set(units) | set(page_names),
            "bytes_list": bytes_list, "stalled": stalled,
            "tail_nrm": tail["continuation"].get("next_record_minimum_bytes"),
            "tail_offset": tail["truncation"].get("next_offset"),
            "guard": guard, "status": responses[0]["status"]}


def omitted_at_stall(root: Path, cands: list[dict], budget: int, **kw) -> tuple[dict, str | None]:
    """Follow the walk to the first zero-progress tail; return (tail, target name).

    The blocked target is the omitted candidate at the tail cursor position in
    input order (candidates not delivered as units and not primary rank 1).
    """
    page = assemble_context(cands, budget, repo_root=root, **kw)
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
            return page, target
        cursor = page["continuation"]["cursor"]
        if cursor is None:
            return page, None
        page = assemble_context(cands, budget, repo_root=root, omitted_cursor=cursor, **kw)
    raise AssertionError("walk guard exceeded")


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = make_std_root(Path(self.temp.name))

    def tearDown(self) -> None:
        self.temp.cleanup()

    # -- strong acceptance helper (Task C) ------------------------------------------

    def assert_hint_obtains_target(self, cands: list[dict], budget: int,
                                   target: str | None = None, **kw) -> int:
        """The hinted next_record_minimum_bytes must let ``target`` be obtained.

        Target defaults to the blocked omitted candidate at the stall offset.
        Re-issues fresh at the hinted budget, walks, asserts:
        target reached, every page <= budget, no zero-progress stall.
        """
        tail, stall_target = omitted_at_stall(self.root, cands, budget, **kw)
        self.assertIsNotNone(tail["continuation"].get("next_record_minimum_bytes"),
                             f"no hint at budget {budget} tail")
        target = target or stall_target
        self.assertIsNotNone(target, "no blocked target identified")
        hint = tail["continuation"]["next_record_minimum_bytes"]
        result = walk(self.root, cands, hint, **kw)
        self.assertIn(target, result["all_names"],
                      f"hint {hint} (from budget {budget}) does not obtain blocked target "
                      f"{target!r}; reached={sorted(result['all_names'])}")
        for size in result["bytes_list"]:
            self.assertLessEqual(size, hint,
                                 f"a page delivered {size} > hinted budget {hint}")
        # The walk must terminate (cursor withheld on a stall - no loop).  A
        # stall for a DIFFERENT blocked record later in the walk is allowed:
        # that record has its own hinted minimum.
        self.assertLess(result["guard"], 40)
        return hint

    def brute_min_obtainable(self, cands: list[dict], target: str, lo: int,
                             hi: int, **kw) -> int | None:
        """Independent byte-wise brute force (tests only): first budget whose
        complete fresh pagination obtains ``target``."""
        for budget in range(lo, hi + 1):
            if target in walk(self.root, cands, budget, **kw)["all_names"]:
                return budget
        return None

    def assert_no_budget_violation(self, result: dict) -> None:
        self.assertEqual(canonical_bytes(result), result["serialized_bytes"])
        if result["status"] != STATUS_BUDGET_INSUFFICIENT:
            self.assertLessEqual(result["serialized_bytes"],
                                 result["budget"]["requested_bytes"])


# ---------------------------------------------------------------------------
# R2 regressions (A01-A08)
# ---------------------------------------------------------------------------

class R3DeepPaginationTests(_Base):
    def test_a01_two_non_primary_second_long(self) -> None:
        cands = many_candidates(2)
        cands[2]["name"] = "hub_long_" + "x" * 240
        target = cands[2]["name"]
        # zero-progress at offset 0 (target hub_01): the hint must obtain hub_01
        hint0 = self.assert_hint_obtains_target(cands, 1000)
        self.assert_hint_obtains_target(cands, 1300)
        # the true deep block: walk 1438 delivers hub_01 then stalls at hub_long
        tail, stall_target = omitted_at_stall(self.root, cands, 1438)
        self.assertEqual(stall_target, target)
        hint = tail["continuation"]["next_record_minimum_bytes"]
        self.assertIsNotNone(hint)
        result = walk(self.root, cands, hint)
        self.assertIn(target, result["all_names"],
                      f"hint {hint} does not obtain {target}")
        self.assertFalse(result["stalled"])

    def test_a02_eight_non_primary_eighth_long(self) -> None:
        cands = many_candidates(8)
        cands[8]["name"] = "hub_long_" + "x" * 240
        target = cands[8]["name"]
        # walk at 1438: pages deliver hub_01..hub_07, stall on the 8th
        tail, stall_target = omitted_at_stall(self.root, cands, 1438)
        self.assertEqual(stall_target, target)
        hint = tail["continuation"]["next_record_minimum_bytes"]
        self.assertIsNotNone(hint)
        result = walk(self.root, cands, hint)
        self.assertIn(target, result["all_names"])
        self.assertFalse(result["stalled"])
        self.assertLessEqual(max(result["bytes_list"]), hint)

    def test_a03_multiple_blocked_candidates_different_lengths(self) -> None:
        cands = many_candidates(6)
        cands[4]["name"] = "hub_long_a_" + "x" * 100
        cands[6]["name"] = "hub_long_b_" + "y" * 180
        for budget in (1438, 1500, 1600):
            tail, stall_target = omitted_at_stall(self.root, cands, budget)
            if stall_target is None:
                continue
            hint = tail["continuation"]["next_record_minimum_bytes"]
            result = walk(self.root, cands, hint)
            self.assertIn(stall_target, result["all_names"],
                          f"budget {budget}: hint {hint} does not obtain {stall_target}")
            self.assertFalse(result["stalled"])

    def test_a04_block_at_middle_pagination_position(self) -> None:
        cands = many_candidates(8)
        cands[4]["name"] = "hub_long_" + "x" * 240   # hub_04: middle entry
        target = cands[4]["name"]
        tail, stall_target = omitted_at_stall(self.root, cands, 1438)
        self.assertEqual(stall_target, target)
        self.assertEqual(tail["truncation"]["next_offset"], 3)
        hint = tail["continuation"]["next_record_minimum_bytes"]
        result = walk(self.root, cands, hint)
        self.assertIn(target, result["all_names"])
        # the hint must never return an unverified/echo value
        self.assertGreaterEqual(hint, 1438)

    def test_a05_block_at_last_page(self) -> None:
        cands = many_candidates(4)
        cands[4]["name"] = "hub_long_" + "x" * 240   # last record
        target = cands[4]["name"]
        tail, stall_target = omitted_at_stall(self.root, cands, 1438)
        self.assertEqual(stall_target, target)
        hint = tail["continuation"]["next_record_minimum_bytes"]
        result = walk(self.root, cands, hint)
        self.assertIn(target, result["all_names"])
        self.assertFalse(result["stalled"])

    def test_a06_hint_equal_current_but_target_not_obtainable(self) -> None:
        cands = many_candidates(8)
        cands[8]["name"] = "hub_long_" + "x" * 240
        target = cands[8]["name"]
        self.assertNotIn(target, walk(self.root, cands, 1438)["all_names"],
                         "sanity: 1438 must not obtain the long target")
        tail, _ = omitted_at_stall(self.root, cands, 1438)
        hint = tail["continuation"]["next_record_minimum_bytes"]
        # the hint must not merely echo a budget that cannot obtain the target
        self.assertIn(target, walk(self.root, cands, hint)["all_names"],
                      f"hint {hint} == 1438-like stall; target not obtainable")
        self.assertNotEqual(hint, 1438)

    def test_a07_hint_lower_current_but_target_not_obtainable(self) -> None:
        cands = many_candidates(8)
        cands[8]["name"] = "hub_long_" + "x" * 240
        target = cands[8]["name"]
        tail, _ = omitted_at_stall(self.root, cands, 1593)
        hint = tail["continuation"]["next_record_minimum_bytes"]
        self.assertIsNotNone(hint)
        self.assertIn(target, walk(self.root, cands, hint)["all_names"],
                      f"budget 1593 returned hint {hint} that cannot obtain target")
        self.assertNotEqual(hint, 1438)
        self.assertGreaterEqual(hint, 1594)

    def test_a08_target_delivered_as_full_unit_after_budget_change(self) -> None:
        # many(8) with hub_04 long: the verified minimum budget (2673 == the
        # byte-wise brute-force minimum) delivers hub_04 as a FULL UNIT.
        cands = many_candidates(8)
        cands[4]["name"] = "hub_long_" + "x" * 240
        target = cands[4]["name"]
        tail, stall_target = omitted_at_stall(self.root, cands, 1438)
        self.assertEqual(stall_target, target)
        hint = tail["continuation"]["next_record_minimum_bytes"]
        result = walk(self.root, cands, hint)
        self.assertIn(target, result["all_names"])
        self.assertIn(target, result["units"],
                      "expected the long target to be delivered as a full unit at the hint")
        for size in result["bytes_list"]:
            self.assertLessEqual(size, hint)


class R3StrongAcceptanceAndBruteforceTests(_Base):
    """Task C: brute-force truth for the small fixtures, exact boundary checks."""

    def test_c_many8_long_bruteforce_and_1593_1594_boundaries(self) -> None:
        cands = many_candidates(8)
        cands[8]["name"] = "hub_long_" + "x" * 240
        target = cands[8]["name"]
        # independent brute force from the blocked budget upward
        brute = self.brute_min_obtainable(cands, target, 1438, 1620)
        self.assertIsNotNone(brute)
        tail, _ = omitted_at_stall(self.root, cands, 1438)
        hint = tail["continuation"]["next_record_minimum_bytes"]
        self.assertEqual(hint, brute,
                         f"solver hint {hint} != brute-force minimum {brute}")
        self.assertFalse(target in walk(self.root, cands, 1593)["all_names"])
        self.assertTrue(target in walk(self.root, cands, 1594)["all_names"])
        self.assertEqual(brute, 1594)
        # every page of the obtaining walk respects the budget
        result = walk(self.root, cands, brute)
        for size in result["bytes_list"]:
            self.assertLessEqual(size, brute)

    def test_c_many2_long_bruteforce(self) -> None:
        cands = many_candidates(2)
        cands[2]["name"] = "hub_long_" + "x" * 240
        target = cands[2]["name"]
        brute = self.brute_min_obtainable(cands, target, 1438, 1620)
        self.assertIsNotNone(brute)
        tail, _ = omitted_at_stall(self.root, cands, 1438)
        hint = tail["continuation"]["next_record_minimum_bytes"]
        self.assertEqual(hint, brute)


# ---------------------------------------------------------------------------
# R5 regressions (A09-A12)
# ---------------------------------------------------------------------------

class R3DigestBindingTests(_Base):
    def _paged_cursor(self, cands: list[dict], budget: int = 1438, **kw):
        r = assemble_context(cands, budget, repo_root=self.root, **kw)
        cursor = r["continuation"]["cursor"]
        self.assertIsNotNone(cursor)
        return budget, cursor

    def test_a09_byte_coordinate_shift_rejected(self) -> None:
        cands = many_candidates(8)
        budget, cursor = self._paged_cursor(cands)
        io_path = self.root / "src" / "io.py"
        original = io_path.read_text(encoding="utf-8")
        lines = original.split("\n")
        lines[0] = lines[0] + "  # padding " + "p" * 90
        io_path.write_text("\n".join(lines), encoding="utf-8")
        try:
            with self.assertRaises(ValueError):
                assemble_context(cands, budget, repo_root=self.root,
                                 omitted_cursor=cursor)
        finally:
            io_path.write_text(original, encoding="utf-8")
        # restored: cursor is valid again
        assemble_context(cands, budget, repo_root=self.root, omitted_cursor=cursor)

    def _big_slice_fixture(self) -> tuple[list[dict], Path]:
        root = Path(self.temp.name) / "bigrepo"
        (root / "src").mkdir(parents=True)
        (root / "src" / "big.py").write_text(
            "\n".join(f"line {i}: some source content for the slice fidelity case"
                      for i in range(1, 40)) + "\n", encoding="utf-8")
        (root / "src" / "big2.py").write_text(
            "\n".join(f"line {i}: another module content for the case"
                      for i in range(1, 40)) + "\n", encoding="utf-8")
        cands = [{"name": "primary_big", "kind": "Function", "file": "src/big.py",
                  "start_line": 1, "end_line": 30, "symbol_id": "symbol:aa",
                  "source": "graph", "rank": 1, "entry_source": ["c0_exact"]}]
        for i in range(1, 6):
            cands.append({"name": f"sec_{i}", "kind": "Function",
                          "file": "src/big2.py", "start_line": 1, "end_line": 4,
                          "symbol_id": f"symbol:s{i}", "source": "graph",
                          "rank": 1 + i, "entry_source": ["derived_camel"]})
        return cands, root

    def test_a10_symbol_validity_valid_to_invalid_rejected(self) -> None:
        cands, root = self._big_slice_fixture()
        hit = None
        for b in range(900, 4000, 3):
            r = assemble_context(cands, b, repo_root=root,
                                 symbol_validity={"symbol:aa": True})
            if r["continuation"]["entries"] and r["continuation"]["cursor"]:
                hit = (b, r)
                break
        self.assertIsNotNone(hit, "no cursor+entries state found")
        b, r = hit
        cursor = r["continuation"]["cursor"]
        with self.assertRaises(ValueError):
            assemble_context(cands, b, repo_root=root, omitted_cursor=cursor,
                             symbol_validity={"symbol:aa": False})
        # same validity keeps working
        again = assemble_context(cands, b, repo_root=root, omitted_cursor=cursor,
                                 symbol_validity={"symbol:aa": True})
        self.assertEqual(again["status"], r["status"])

    def test_a11_symbol_validity_invalid_to_valid_rejected(self) -> None:
        cands, root = self._big_slice_fixture()
        hit = None
        for b in range(900, 4000, 3):
            r = assemble_context(cands, b, repo_root=root,
                                 symbol_validity={"symbol:aa": False})
            if r["continuation"]["cursor"] and r["omitted_by_budget"]:
                hit = (b, r)
                break
        self.assertIsNotNone(hit, "no paginated state found")
        b, r = hit
        cursor = r["continuation"]["cursor"]
        with self.assertRaises(ValueError):
            assemble_context(cands, b, repo_root=root, omitted_cursor=cursor,
                             symbol_validity={"symbol:aa": True})

    def test_a12_unrelated_append_keeps_cursor_valid(self) -> None:
        cands = many_candidates(8)
        budget = 1438
        base = assemble_context(cands, budget, repo_root=self.root)
        cursor = base["continuation"]["cursor"]
        self.assertIsNotNone(cursor)
        audit = self.root / "src" / "audit_note.py"
        audit.write_text("# unrelated trailing file\n", encoding="utf-8")
        io_path = self.root / "src" / "io.py"
        original = io_path.read_bytes()
        io_path.write_bytes(original + b"# trailing comment beyond the slice\n")
        try:
            again = assemble_context(cands, budget, repo_root=self.root,
                                     omitted_cursor=cursor)
            self.assertEqual(again["serialized_bytes"], base["serialized_bytes"])
            fresh = assemble_context(cands, budget, repo_root=self.root)
            self.assertEqual(fresh["continuation"]["cursor"], cursor)
        finally:
            io_path.write_bytes(original)
            audit.unlink()


class R4SharedSliceMinimumBudgetTests(_Base):
    """R4: shared-slice full-unit-route minimum budget must be exact and
    independent of the request budget's digit width (round-4 narrow fix after
    the third-round review: shared slice between the primary and non-primary
    candidates made the full-unit-route boundary 1411 miss the candidate set,
    so 0/990-999 returned 1429 instead of 1411).
    """

    def _shared_fixture(self, share_count: int) -> list[dict]:
        cands = many_candidates(share_count + 1)
        for k in range(1, share_count + 1):
            cands[k].update(file="src/io.py", start_line=3, end_line=4)
        return cands

    def _root_crlf(self) -> Path:
        root = Path(self.temp.name) / "repo_crlf"
        (root / "src").mkdir(parents=True)
        (root / "src" / "io.py").write_bytes(IO_SRC.replace("\n", "\r\n").encode("utf-8"))
        (root / "src" / "hub.py").write_bytes(HUB_SRC.replace("\n", "\r\n").encode("utf-8"))
        return root

    def _brute(self, root: Path, cands: list[dict], name: str, hi: int = 2200) -> int:
        """Independent byte-wise brute force over the public assembly entry."""
        for budget in range(0, hi + 1):
            if name in walk(root, cands, budget)["all_names"]:
                return budget
        self.fail(f"{name} not obtainable up to {hi}")

    def _hint(self, root: Path, cands: list[dict], budget: int):
        r = assemble_context(cands, budget, repo_root=root)
        return r["continuation"].get("next_record_minimum_bytes"), r["status"]

    def test_r4_master_fixture_insufficient_path(self) -> None:
        cands = self._shared_fixture(1)
        for budget in (0, 700, 900):
            hint, status = self._hint(self.root, cands, budget)
            self.assertEqual(status, STATUS_BUDGET_INSUFFICIENT)
            self.assertEqual(hint, 1411,
                             f"budget_insufficient path (budget {budget}): hint {hint} != 1411")
        self.assertNotIn("hub_01", walk(self.root, cands, 1410)["all_names"])
        self.assertIn("hub_01", walk(self.root, cands, 1411)["all_names"])

    def test_r4_master_fixture_three_digit_budgets(self) -> None:
        cands = self._shared_fixture(1)
        for budget in range(990, 1000):
            hint, status = self._hint(self.root, cands, budget)
            self.assertNotEqual(status, STATUS_BUDGET_INSUFFICIENT)
            self.assertEqual(hint, 1411,
                             f"three-digit budget {budget}: hint {hint} != 1411")

    def test_r4_master_fixture_four_digit_budgets(self) -> None:
        cands = self._shared_fixture(1)
        for budget in (1000, 1100, 1300, 1410):
            hint, _ = self._hint(self.root, cands, budget)
            self.assertEqual(hint, 1411,
                             f"four-digit budget {budget}: hint {hint} != 1411")
        self.assertNotIn("hub_01", walk(self.root, cands, 1410)["all_names"])
        self.assertIn("hub_01", walk(self.root, cands, 1411)["all_names"])

    def test_r4_digit_width_independence(self) -> None:
        cands = self._shared_fixture(1)
        hints = {}
        for budget in (0, 9, 99, 990, 999, 1000, 1100, 1300, 1410):
            hint, _ = self._hint(self.root, cands, budget)
            self.assertIsNotNone(hint, f"budget {budget}: no hint")
            hints[budget] = hint
        self.assertEqual(set(hints.values()), {1411},
                         f"minimum varies with the request digit width: {hints}")

    def test_r4_share_counts_match_bruteforce(self) -> None:
        for share_count in (1, 2, 3, 5):
            cands = self._shared_fixture(share_count)
            brute = self._brute(self.root, cands, "hub_01")
            self.assertNotIn("hub_01", walk(self.root, cands, brute - 1)["all_names"],
                             f"share={share_count}: hub_01 obtainable at {brute - 1}")
            self.assertIn("hub_01", walk(self.root, cands, brute)["all_names"])
            probes = [b for b in (0, 500, 990, 995, 999, 1000, 1100, 1200, 1300)
                      if b < brute]
            probes.append(brute - 1)
            for budget in sorted(set(probes)):
                hint, _ = self._hint(self.root, cands, budget)
                self.assertEqual(hint, brute,
                                 f"share={share_count} budget={budget}: hint {hint} != brute {brute}")

    def test_r4_shared_slice_lf_and_crlf(self) -> None:
        for label, root in (("lf", self.root), ("crlf", self._root_crlf())):
            cands = self._shared_fixture(1)
            brute = self._brute(root, cands, "hub_01")
            self.assertGreater(brute, 0)
            self.assertNotIn("hub_01", walk(root, cands, brute - 1)["all_names"],
                             f"{label}: obtainable at {brute - 1}")
            self.assertIn("hub_01", walk(root, cands, brute)["all_names"])
            probes = [b for b in (0, 990, 995, 999, 1000, 1100) if b < brute]
            probes.append(brute - 1)
            for budget in sorted(set(probes)):
                hint, _ = self._hint(root, cands, budget)
                self.assertEqual(hint, brute,
                                 f"{label} budget {budget}: hint {hint} != brute {brute}")


if __name__ == "__main__":
    unittest.main()
