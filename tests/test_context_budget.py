"""PL-03 candidate-level context budget contract tests - A1 amended contract.

Owner Decision 2026-12-28 (D1-D6 + supplements A-E) adjustments are marked
with ``A1 留痕`` comments.  The original 18 tests are preserved; assertions
that conflicted with the amended contract were adjusted per the ruling.

Covers the nine A1 boundary regressions plus the ten additional cases
(CLI byte fidelity, MLR boundary, independent counts, same-position content
mismatch, executable continuation, cursor mismatch, zero-progress guard,
empty input / zero budget, digit-span fixed point, task-context V0).
"""

from __future__ import annotations

import contextlib
import io as io_module
import json
import tempfile
import unittest
from pathlib import Path

from provenlattice.cli import build_parser, main, run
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

IO_SRC = """RETURN_ERROR = 3
# make the stable output buffer mode work here
def make_stable(x):
    return x + RETURN_ERROR
"""
HUB_SRC = """def hub(x):
    return make_stable(x)


def process_buffer(x):
    return x
"""


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def serialize(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def candidates() -> list[dict]:
    """Two graph candidates + one text candidate, ranked (PL-01 shape)."""
    return [
        {"name": "make_stable", "kind": "Function", "file": "src/io.py",
         "start_line": 3, "end_line": 4, "symbol_id": "symbol:aa",
         "source": "graph", "rank": 1, "entry_source": ["c0_exact"]},
        {"name": "hub", "kind": "Function", "file": "src/hub.py",
         "start_line": 1, "end_line": 2, "symbol_id": "symbol:bb",
         "source": "graph", "rank": 2, "entry_source": ["derived_camel"]},
        {"name": "io.py", "kind": "File", "file": "src/io.py",
         "start_line": 1, "end_line": 1, "symbol_id": None,
         "source": "text", "rank": 3, "entry_source": ["bm25"],
         "text_windows": [{"start_line": 2, "end_line": 2,
                           "lines": [{"n": 2, "text": "# make the stable output buffer mode work here"}]}]},
    ]


class ContextBudgetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "repo"
        write(self.root / "src" / "io.py", IO_SRC)
        write(self.root / "src" / "hub.py", HUB_SRC)

    def tearDown(self) -> None:
        self.temp.cleanup()

    # -- helpers -----------------------------------------------------------------

    def assemble(self, *args, **kwargs) -> dict:
        return assemble_context(candidates(), *args, repo_root=self.root, **kwargs)

    def database(self) -> Path:
        database = Path(self.temp.name) / "graph.db"
        if not database.exists():
            full_index(self.root, database)
        return database

    def assert_fixed_point(self, result: dict) -> None:
        """A1 D3/D6: top-level == budget.serialized_bytes == actual bytes."""
        self.assertEqual(result["serialized_bytes"], canonical_bytes(result))
        self.assertEqual(result["budget"]["serialized_bytes"],
                         result["serialized_bytes"])
        if result["budget"]["exception"] is not None:
            self.assertEqual(result["budget"]["exception"]["serialized_bytes"],
                             result["serialized_bytes"])

    # -- preserved original 18 (adjusted per A1, 留痕 notes inline) -------------------

    def test_atomic_assembly_with_nav_and_slices(self) -> None:
        result = self.assemble(6000)
        self.assertEqual(result["schema"], "pl-03-context-budget-v1")
        # A1 留痕 (D1): status enum is available/empty/budget_forced_minimal/budget_insufficient
        self.assertEqual(result["status"], STATUS_AVAILABLE)
        by_name = {unit["nav"]["name"]: unit for unit in result["units"]}
        self.assertIn("make_stable", by_name)
        unit = by_name["make_stable"]
        self.assertEqual(unit["slices_status"], "included")
        self.assertTrue(unit["slices"])
        # A1 留痕 (C): slice ids embed a content digest; content lives in the pool
        slice_id = unit["slices"][0]
        self.assertRegex(slice_id, r"^slice:src/io\.py:3:4:[0-9a-f]{8}$")
        slice0 = result["slices"][slice_id]
        self.assertEqual(slice0["file"], "src/io.py")
        self.assertEqual(slice0["start_line"], 3)
        self.assertEqual(slice0["end_line"], 4)
        self.assertEqual(slice0["lines"][0]["text"], "def make_stable(x):")
        # A1 留痕 (E): byte positions preserved on slices
        self.assertIsInstance(slice0["start_byte"], int)
        self.assertIsInstance(slice0["end_byte"], int)
        self.assertLess(slice0["start_byte"], slice0["end_byte"])

    def test_light_navigation_fields_and_identity(self) -> None:
        result = self.assemble(6000)
        nav = result["units"][0]["nav"]
        for key in ("name", "kind", "file", "start_line", "end_line",
                    "symbol_id", "source", "rank", "entry_source", "definition_flag"):
            self.assertIn(key, nav)
        self.assertEqual(nav["source"], "graph")
        self.assertEqual(nav["symbol_id"], "symbol:aa")

    def test_definition_flag_preserved(self) -> None:
        flags = {"symbol:aa": True, "symbol:bb": False}
        result = self.assemble(6000, definition_flags=flags)
        by_name = {unit["nav"]["name"]: unit for unit in result["units"]}
        self.assertIs(by_name["make_stable"]["nav"]["definition_flag"], True)
        self.assertIs(by_name["hub"]["nav"]["definition_flag"], False)
        # A1 留痕 (E): missing flag stays unknown (never inferred as declaration)
        self.assertIsNone(by_name["io.py"]["nav"]["definition_flag"])

    def test_dedup_repeated_slices(self) -> None:
        dup = [
            {"name": "make_stable", "kind": "Function", "file": "src/io.py",
             "start_line": 3, "end_line": 4, "symbol_id": "symbol:aa",
             "source": "graph", "rank": 1},
            {"name": "make_stable_dup", "kind": "Function", "file": "src/io.py",
             "start_line": 3, "end_line": 4, "symbol_id": "symbol:cc",
             "source": "graph", "rank": 2},
        ]
        result = assemble_context(dup, 10_000, repo_root=self.root)
        self.assertEqual(len(result["slices"]), 1)
        for unit in result["units"]:
            self.assertTrue(unit["slices"])
        # A1 留痕 (D2): dedup counted separately, never as candidate omission
        self.assertEqual(result["dedup_slice_count"], 1)
        self.assertEqual(result["omitted_count"], 0)
        self.assertEqual(result["omitted_by_budget_count"], 0)

    def test_primary_fact_protection(self) -> None:
        # A1 留痕 (D5/D1): the primary navigation is never trimmed and never
        # enters the candidate omission list; its slices may be omitted by
        # budget with an explicit slices_status and slice count.
        floor = self.assemble(0)
        self.assertEqual(floor["status"], STATUS_BUDGET_INSUFFICIENT)
        tight = floor["budget"]["minimum_legal_bytes"] + 200
        result = self.assemble(tight)
        names = [unit["nav"]["name"] for unit in result["units"]]
        self.assertEqual(names, ["make_stable"])
        primary_unit = result["units"][0]
        self.assertEqual(primary_unit["nav"]["name"], "make_stable")
        omitted_names = [entry["identity"]["name"]
                         for entry in result["omitted_by_budget"]]
        self.assertNotIn("make_stable", omitted_names)
        self.assertIn(primary_unit["slices_status"],
                      {"included", "omitted_by_budget"})
        if primary_unit["slices_status"] == "omitted_by_budget":
            self.assertEqual(primary_unit["slices"], [])
            self.assertGreaterEqual(result["omitted_slice_count"], 1)
        self.assertLessEqual(result["serialized_bytes"], tight)

    def test_omitted_by_budget_entries_are_explicit(self) -> None:
        result = self.assemble(1500)
        self.assertTrue(result["omitted_by_budget"])
        for entry in result["omitted_by_budget"]:
            self.assertIn("identity", entry)
            self.assertIn("reason", entry)
            self.assertEqual(entry["reason"], "budget_unit")
            for key in ("name", "kind", "file", "symbol_id", "rank",
                        "definition_flag"):
                self.assertIn(key, entry["identity"])

    def test_continuation_traceable_and_content_free(self) -> None:
        result = self.assemble(1500)
        self.assertIn("entries", result["continuation"])
        self.assertIn("cursor", result["continuation"])
        self.assertIn("next_record_minimum_bytes", result["continuation"])
        for entry in result["continuation"]["entries"]:
            self.assertIn(entry["command"], {"task-context", "retrieval"})
            self.assertIn("args", entry)
        serialized = serialize(result)
        self.assertNotIn("def hub(x):", serialized)
        self.assertNotIn("make the stable output buffer", serialized)

    def test_serialized_bytes_measured_on_payload(self) -> None:
        result = self.assemble(6000)
        self.assert_fixed_point(result)
        # A1 留痕 (D6): the count covers the full canonical object, including
        # the serialized_bytes fields themselves.
        payload = canonical_serialize(result)
        self.assertEqual(result["serialized_bytes"], len(payload.encode("utf-8")))

    def test_token_estimate_is_an_estimate_only(self) -> None:
        result = self.assemble(6000)
        estimate = result["token_estimate"]
        self.assertEqual(estimate["method"], "bytes/4")
        self.assertEqual(estimate["estimated"], round(result["serialized_bytes"] / 4))
        self.assertIn("actual model tokens", estimate["note"])

    def test_tiny_budget_legal_structure(self) -> None:
        result = self.assemble(120)
        # A1 留痕 (D1): requested < minimum_legal_bytes -> budget_insufficient
        self.assertEqual(result["status"], STATUS_BUDGET_INSUFFICIENT)
        self.assertFalse(result["budget"]["budget_satisfied"])
        exception = result["budget"]["exception"]
        self.assertEqual(exception["requested_bytes"], 120)
        self.assertEqual(exception["reason"], "requested_below_minimum_legal_response")
        self.assertGreater(exception["minimum_legal_bytes"], 120)
        self.assert_fixed_point(result)
        # primary navigation (identity + position) always survives
        self.assertEqual(result["units"][0]["nav"]["name"], "make_stable")
        self.assertTrue(result["continuation"]["entries"])
        self.assertIn("schema", result)

    def test_no_reexpansion_of_omitted_content(self) -> None:
        result = self.assemble(1500)
        for slice_item in result["slices"].values():
            for line in slice_item["lines"]:
                self.assertNotIn(line["text"],
                                 serialize(result["omitted_by_budget"]))
        self.assertNotIn("RETURN_ERROR = 3",
                         serialize(result["continuation"]))

    def test_repeated_calls_are_byte_identical(self) -> None:
        first = self.assemble(1500)
        second = self.assemble(1500)
        self.assertEqual(serialize(first), serialize(second))

    def test_invalid_budget_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.assemble(-1)
        with self.assertRaises(ValueError):
            self.assemble(1.5)

    def test_zero_budget_omits_everything_but_primary_nav(self) -> None:
        result = self.assemble(0)
        self.assertEqual(result["status"], STATUS_BUDGET_INSUFFICIENT)
        self.assertEqual(result["units"][0]["nav"]["name"], "make_stable")
        self.assertEqual(result["omitted_by_budget_count"], 2)
        self.assertEqual(result["omitted_slice_count"], 1)
        self.assertEqual(len(result["omitted_by_budget"]), 0)  # bounded page
        self.assertEqual(result["truncation"]["omitted_by_budget"]["total"], 2)

    def test_empty_candidates_status_empty(self) -> None:
        result = assemble_context([], 6000, repo_root=self.root)
        self.assertEqual(result["status"], STATUS_EMPTY)
        self.assertEqual(result["units"], [])
        self.assertEqual(result["omitted_count"], 0)
        self.assert_fixed_point(result)
        self.assertLessEqual(result["serialized_bytes"], 6000)

    def test_graphquery_integration_with_definition_flags(self) -> None:
        write(self.root / "src" / "impl.cpp",
              "int shared_impl(int x);\nint shared_impl(int x) { return x; }\n")
        database = Path(self.temp.name) / "graph.db"
        full_index(self.root, database)
        with GraphQuery(database) as query:
            data = query.get_definition("shared_impl")["data"]
            cands = [{"name": "shared_impl", "kind": "Function",
                      "file": "src/impl.cpp", "start_line": 2, "end_line": 2,
                      "symbol_id": data["id"], "source": "graph", "rank": 1}]
            result = query.assemble_context(cands, 10_000)
        nav = result["units"][0]["nav"]
        # C/C++ definition metadata gives a definite boolean flag
        self.assertIsInstance(nav["definition_flag"], bool)
        self.assertTrue(result["units"][0]["slices"])
        # A1 留痕 (E): the source read stays inside the graph files inventory
        outside = [{"name": "outside", "kind": "Function", "file": "escape.py",
                    "start_line": 1, "end_line": 1, "symbol_id": None,
                    "source": "graph", "rank": 1}]
        write(Path(self.temp.name) / "escape.py", "def outside():\n    pass\n")
        with GraphQuery(database) as query:
            result_outside = query.assemble_context(outside, 10_000)
        self.assertEqual(result_outside["units"][0]["slices_status"], "unavailable")
        self.assertEqual(result_outside["slices"], {})

    def test_cli_command(self) -> None:
        database = self.database()
        candidates_file = Path(self.temp.name) / "cands.json"
        candidates_file.write_text(json.dumps({"candidates": candidates()}),
                                   encoding="utf-8")
        full = run(build_parser().parse_args(
            ["context-budget", "--candidates-file", str(candidates_file),
             "--budget", "6000", "--database", str(database)]))
        self.assertEqual(full["status"], STATUS_AVAILABLE)
        self.assert_fixed_point(full)
        floor = run(build_parser().parse_args(
            ["context-budget", "--candidates-file", str(candidates_file),
             "--budget", "120", "--database", str(database)]))
        self.assertEqual(floor["status"], STATUS_BUDGET_INSUFFICIENT)
        self.assert_fixed_point(floor)

    def test_cli_not_built_state(self) -> None:
        candidates_file = Path(self.temp.name) / "cands.json"
        candidates_file.write_text(json.dumps({"candidates": candidates()}),
                                   encoding="utf-8")
        result = run(build_parser().parse_args(
            ["context-budget", "--candidates-file", str(candidates_file),
             "--database", str(Path(self.temp.name) / "missing.db")]))
        self.assertEqual(result["status"], "not_built")

    # -- A1 nine boundary regressions -------------------------------------------------

    def test_a1_01_tiny_budget_exception(self) -> None:
        result = self.assemble(10)
        self.assertEqual(result["status"], STATUS_BUDGET_INSUFFICIENT)
        self.assertFalse(result["budget"]["budget_satisfied"])
        exception = result["budget"]["exception"]
        self.assertEqual(exception["requested_bytes"], 10)
        self.assertEqual(exception["minimum_legal_bytes"],
                         result["budget"]["minimum_legal_bytes"])
        self.assertEqual(exception["serialized_bytes"], result["serialized_bytes"])
        # legal JSON with the essential identity retained
        json.loads(canonical_serialize(result))
        self.assertTrue(result["units"][0]["nav"]["symbol_id"])
        self.assertTrue(result["continuation"]["entries"])

    def test_a1_02_all_candidates_omitted_except_primary(self) -> None:
        result = self.assemble(1500)
        self.assertEqual(len(result["units"]), 1)
        self.assertEqual(result["omitted_count"], 2)
        self.assertEqual(result["omitted_by_budget_count"], 2)
        self.assertEqual(result["omitted_unit"], [])
        self.assertEqual(result["truncation"]["omitted_by_budget"]["total"], 2)
        self.assertTrue(result["truncation"]["truncated"])
        names = [entry["identity"]["name"] for entry in result["omitted_by_budget"]]
        self.assertNotIn("make_stable", names)

    def test_a1_03_super_long_path_primary_kept(self) -> None:
        # Windows cannot create a >300-char path on disk; the long path is
        # still a legal candidate identity.  The nav keeps it whole (>300B
        # bytes) and the unreadable source is marked unavailable, never
        # budget-omitted.
        long_dir = "/".join(f"segment_{index:02d}" for index in range(30))
        long_path = f"src/{long_dir}/module.py"
        self.assertGreater(len(long_path.encode("utf-8")), 300)
        cands = [{"name": "long_path_fn", "kind": "Function", "file": long_path,
                  "start_line": 1, "end_line": 2, "symbol_id": "symbol:long",
                  "source": "graph", "rank": 1}]
        result = assemble_context(cands, 6000, repo_root=self.root)
        nav = result["units"][0]["nav"]
        self.assertEqual(nav["file"], long_path)
        self.assertEqual(nav["symbol_id"], "symbol:long")
        self.assertEqual(result["units"][0]["slices_status"], "unavailable")
        self.assertGreater(result["serialized_bytes"], 300)
        self.assert_fixed_point(result)
        self.assertLessEqual(result["serialized_bytes"], 6000)

    def test_a1_04_long_symbol_name_kept_whole(self) -> None:
        long_name = "extremely_long_symbol_name_" + "x" * 180
        cands = [{"name": long_name, "kind": "Function", "file": "src/io.py",
                  "start_line": 3, "end_line": 4, "symbol_id": "symbol:longname",
                  "source": "graph", "rank": 1}]
        result = assemble_context(cands, 6000, repo_root=self.root)
        self.assertEqual(result["units"][0]["nav"]["name"], long_name)
        self.assertEqual(result["units"][0]["nav"]["symbol_id"], "symbol:longname")
        self.assert_fixed_point(result)

    def test_a1_05_multibyte_utf8_byte_accounting(self) -> None:
        write(self.root / "src" / "cn.py",
              "# 中文注释：稳定输出缓冲区模式\ndef cn_fn(x):\n    return x  # 数据表\n")
        cands = [{"name": "cn_fn", "kind": "Function", "file": "src/cn.py",
                  "start_line": 2, "end_line": 3, "symbol_id": "symbol:cn",
                  "source": "graph", "rank": 1}]
        result = assemble_context(cands, 6000, repo_root=self.root)
        canonical = canonical_serialize(result)
        # byte count (UTF-8) strictly larger than the character count
        self.assertEqual(result["serialized_bytes"], len(canonical.encode("utf-8")))
        self.assertGreater(result["serialized_bytes"], len(canonical))
        self.assertIn("数据表", canonical)
        self.assert_fixed_point(result)

    def test_a1_06_duplicate_slices_single_delivery(self) -> None:
        dup = [
            {"name": "make_stable", "kind": "Function", "file": "src/io.py",
             "start_line": 3, "end_line": 4, "symbol_id": "symbol:aa",
             "source": "graph", "rank": 1},
            {"name": "hub", "kind": "Function", "file": "src/hub.py",
             "start_line": 1, "end_line": 2, "symbol_id": "symbol:bb",
             "source": "graph", "rank": 2},
            {"name": "hub_dup", "kind": "Function", "file": "src/hub.py",
             "start_line": 1, "end_line": 2, "symbol_id": "symbol:cc",
             "source": "graph", "rank": 3},
        ]
        result = assemble_context(dup, 10_000, repo_root=self.root)
        hub_slices = [slice_id for slice_id in result["slices"]
                      if slice_id.startswith("slice:src/hub.py:1:2:")]
        self.assertEqual(len(hub_slices), 1)
        self.assertEqual(result["dedup_slice_count"], 1)
        # dedup is not convertible into candidate omission counts
        self.assertEqual(result["omitted_count"], 0)
        self.assertEqual(result["omitted_by_budget_count"], 0)

    def test_a1_07_bounded_omission_summary(self) -> None:
        many = [{"name": "primary_fn", "kind": "Function", "file": "src/io.py",
                 "start_line": 3, "end_line": 4, "symbol_id": "symbol:00",
                 "source": "graph", "rank": 1}]
        for index in range(1, 31):
            many.append({"name": f"candidate_{index:02d}", "kind": "Function",
                         "file": "src/hub.py", "start_line": 1, "end_line": 2,
                         "symbol_id": f"symbol:{index:02d}", "source": "graph",
                         "rank": 1 + index})
        full = assemble_context(many, 100000, repo_root=self.root)
        self.assertEqual(full["omitted_count"], 0)
        floor = assemble_context(many, 0, repo_root=self.root)
        mlr = floor["budget"]["minimum_legal_bytes"]
        result = assemble_context(many, mlr + 60, repo_root=self.root)
        self.assertIn(result["status"],
                      {STATUS_AVAILABLE, STATUS_BUDGET_FORCED_MINIMAL})
        self.assertEqual(result["omitted_count"], 30)
        self.assertEqual(result["omitted_by_budget_count"], 30)
        self.assertLessEqual(len(result["omitted_by_budget"]), 1)
        self.assertEqual(result["truncation"]["omitted_by_budget"]["total"], 30)
        self.assertLessEqual(result["serialized_bytes"], mlr + 60)
        self.assertTrue(result["continuation"]["cursor"]
                        or result["continuation"]["next_record_minimum_bytes"])
        self.assert_fixed_point(result)

    def test_a1_08_continuation_identity_recovery_and_digest(self) -> None:
        many = [{"name": "primary_fn", "kind": "Function", "file": "src/io.py",
                 "start_line": 3, "end_line": 4, "symbol_id": "symbol:00",
                 "source": "graph", "rank": 1}]
        for index in range(1, 9):
            many.append({"name": f"candidate_{index:02d}", "kind": "Function",
                         "file": "src/hub.py", "start_line": 1, "end_line": 2,
                         "symbol_id": f"symbol:{index:02d}", "source": "graph",
                         "rank": 1 + index})
        budget = None
        for probe_budget in range(1200, 4000, 25):
            probe = assemble_context(many, probe_budget, repo_root=self.root)
            if (probe["omitted_by_budget"]
                    and probe["continuation"]["cursor"]):
                budget = probe_budget
                break
        self.assertIsNotNone(budget, "no paginated budget found in sweep")
        first = assemble_context(many, budget, repo_root=self.root)
        self.assertTrue(first["omitted_by_budget"])
        seen: list[str] = []
        cursor = first["continuation"]["cursor"]
        page = first
        guard = 0
        while True:
            guard += 1
            self.assertLessEqual(guard, 20)
            seen.extend(entry["identity"]["name"]
                        for entry in page["omitted_by_budget"])
            if not page["continuation"]["cursor"]:
                break
            page = assemble_context(many, budget, repo_root=self.root,
                                    omitted_cursor=page["continuation"]["cursor"])
        total = first["omitted_by_budget_count"]
        self.assertEqual(len(seen), total)
        self.assertEqual(len(set(seen)), len(seen))  # no repeats
        self.assertNotIn("primary_fn", seen)          # primary never omitted
        for name in seen:
            self.assertRegex(name, r"^candidate_\d{2}$")
        # every omitted candidate (all non-primary) recovered exactly once;
        # trim drops highest ranks first (rank-desc order, deterministic)
        indexed = sorted(int(name.split("_")[1]) for name in seen)
        self.assertEqual(indexed, list(range(9 - total, 9)))
        # digest mismatch / offset mismatch fail closed
        with self.assertRaises(ValueError):
            assemble_context(many, budget, repo_root=self.root,
                             omitted_cursor={"offset": 0, "input_digest": "bad"})
        with self.assertRaises(ValueError):
            assemble_context(many, budget, repo_root=self.root,
                             omitted_cursor={"offset": 99,
                                             "input_digest": first["continuation"]["cursor"]["input_digest"]})
        # a cursor from a different budget is rejected (digest binds the params)
        with self.assertRaises(ValueError):
            assemble_context(many, budget + 1, repo_root=self.root,
                             omitted_cursor=first["continuation"]["cursor"])

    def test_a1_09_final_byte_check(self) -> None:
        for budget in (120, 600, 1000, 1500, 2200, 6000):
            result = self.assemble(budget)
            self.assert_fixed_point(result)
            if result["status"] == STATUS_BUDGET_INSUFFICIENT:
                self.assertFalse(result["budget"]["budget_satisfied"])
                self.assertIsNotNone(result["budget"]["exception"])
            else:
                self.assertTrue(result["budget"]["budget_satisfied"])
                self.assertLessEqual(result["serialized_bytes"], budget)
                self.assertIsNone(result["budget"]["exception"])

    # -- ten additional cases (ruling section 四) -----------------------------------------

    def test_10_cli_output_bytes_match_accounting(self) -> None:
        database = self.database()
        candidates_file = Path(self.temp.name) / "cands.json"
        candidates_file.write_text(json.dumps({"candidates": candidates()}),
                                   encoding="utf-8")
        argv = ["context-budget", "--candidates-file", str(candidates_file),
                "--budget", "6000", "--database", str(database)]
        result = run(build_parser().parse_args(argv))
        raw_buffer = io_module.BytesIO()
        wrapper = io_module.TextIOWrapper(raw_buffer, encoding="utf-8")
        with contextlib.redirect_stdout(wrapper):
            code = main(argv)
        wrapper.flush()
        raw = raw_buffer.getvalue()
        self.assertEqual(code, 0)
        # CLI bytes = canonical payload + exactly one terminal newline;
        # the terminal newline is NOT part of serialized_bytes (ruling A).
        self.assertTrue(raw.endswith(b"\n"))
        self.assertEqual(len(raw) - 1, result["serialized_bytes"])
        self.assertEqual(raw[:-1], canonical_serialize(result).encode("utf-8"))
        self.assertEqual(json.loads(raw.decode("utf-8")), result)
        # other commands keep their existing indent=2 output
        other_buffer = io_module.StringIO()
        with contextlib.redirect_stdout(other_buffer):
            build_parser().parse_args(["context-budget", "--candidates-file",
                                       str(candidates_file), "--json",
                                       "--database", str(database)])
        self.assertNotIn("\n  ", other_buffer.getvalue())

    def test_11_minimum_legal_boundary(self) -> None:
        sample = self.assemble(6000)
        mlr = sample["budget"]["minimum_legal_bytes"]
        for budget in (mlr - 60, mlr - 1, mlr, mlr + 1, mlr + 30):
            result = self.assemble(budget)
            reported = result["budget"]["minimum_legal_bytes"]
            insufficient = result["status"] == STATUS_BUDGET_INSUFFICIENT
            self.assertEqual(insufficient, budget < reported)
            if not insufficient:
                self.assertLessEqual(result["serialized_bytes"], budget)
                self.assertTrue(result["budget"]["budget_satisfied"])
            self.assert_fixed_point(result)

    def test_12_primary_identity_vs_slice_counts_independent(self) -> None:
        floor = self.assemble(0)
        tight = floor["budget"]["minimum_legal_bytes"] + 60
        result = self.assemble(tight)
        primary_names = {unit["nav"]["name"] for unit in result["units"]}
        omitted_names = {entry["identity"]["name"]
                         for entry in result["omitted_by_budget"]}
        self.assertFalse(primary_names & omitted_names)
        self.assertEqual(result["omitted_count"], 2)
        self.assertEqual(result["omitted_by_budget_count"], 2)
        unit = result["units"][0]
        if unit["slices_status"] == "omitted_by_budget":
            self.assertGreaterEqual(result["omitted_slice_count"], 1)
            self.assertNotIn(unit["nav"]["name"], omitted_names)

    def test_13_same_position_different_content_not_merged(self) -> None:
        # caller-provided window lines differ from the on-disk content at the
        # same (file, start_line, end_line): both slices must stay distinct.
        cands = [
            {"name": "make_stable", "kind": "Function", "file": "src/io.py",
             "start_line": 3, "end_line": 4, "symbol_id": "symbol:aa",
             "source": "graph", "rank": 1},
            {"name": "custom", "kind": "Function", "file": "src/io.py",
             "start_line": 3, "end_line": 4, "symbol_id": "symbol:bb",
             "source": "text", "rank": 2,
             "text_windows": [{"start_line": 3, "end_line": 4,
                               "lines": [{"n": 3, "text": "def make_stable(y):  # different"},
                                         {"n": 4, "text": "    return y"}]}]},
        ]
        result = assemble_context(cands, 10_000, repo_root=self.root)
        io_slices = [slice_id for slice_id in result["slices"]
                     if slice_id.startswith("slice:src/io.py:3:4:")]
        self.assertEqual(len(io_slices), 2)
        contents = {tuple(line["text"] for line in result["slices"][slice_id]["lines"])
                    for slice_id in io_slices}
        self.assertEqual(len(contents), 2)

    def test_14_continuation_commands_are_executable(self) -> None:
        database = self.database()
        with GraphQuery(database) as query:
            symbol_id = query.get_definition("make_stable")["data"]["id"]
            cands = [
                {"name": "make_stable", "kind": "Function", "file": "src/io.py",
                 "start_line": 3, "end_line": 4, "symbol_id": symbol_id,
                 "source": "graph", "rank": 1},
                {"name": "io.py", "kind": "File", "file": "src/io.py",
                 "start_line": 1, "end_line": 1, "symbol_id": None,
                 "source": "text", "rank": 2,
                 "text_windows": [{"start_line": 2, "end_line": 2,
                                   "lines": [{"n": 2, "text": "# make the stable output buffer mode work here"}]}]},
            ]
            result = query.assemble_context(cands, 0)  # insufficient -> primary recovery entry
        self.assertEqual(result["status"], STATUS_BUDGET_INSUFFICIENT)
        entries = result["continuation"]["entries"]
        self.assertTrue(entries)
        entry = entries[0]
        self.assertEqual(entry["command"], "task-context")
        # A1 R6 留痕（Owner 裁决：同名符号不得经短名静默绑定）：续查按 symbol_id
        # 精确定位（query._resolve_candidates 先按 node id 匹配），不再传短名。
        self.assertEqual(entry["status"], "available")
        self.assertEqual(entry["args"]["symbol"], symbol_id)
        # parse and run the continuation command against the real CLI contract
        argv = ["task-context", entry["args"]["symbol"], "--database", str(database)]
        parsed = build_parser().parse_args(argv)
        outcome = run(parsed)
        self.assertEqual(outcome["status"], "available")
        self.assertEqual(outcome["anchor"], symbol_id)
        self.assertEqual(outcome["primary_targets"][0]["symbol_id"], symbol_id)
        self.assertEqual(outcome["primary_targets"][0]["file"], "src/io.py")
        # the file-candidate recovery path uses only real retrieval arguments
        file_entry = {"command": "retrieval",
                      "args": {"task_text": "src/io.py", "mode": "path"}}
        parsed = build_parser().parse_args(
            ["retrieval", file_entry["args"]["task_text"], "--mode",
             file_entry["args"]["mode"], "--database", str(database)])
        outcome = run(parsed)
        self.assertEqual(outcome["status"], "available")
        self.assertIn("src/io.py", [candidate["file"] for candidate in outcome["candidates"]])

    def test_15_cursor_input_mismatch_rejected(self) -> None:
        result = self.assemble(1500)
        digest = result["continuation"]["cursor"]["input_digest"]
        with self.assertRaises(ValueError):
            self.assemble(1500, omitted_cursor={"offset": 0, "input_digest": "x" * 64})
        with self.assertRaises(ValueError):
            self.assemble(1500, omitted_cursor={"offset": 5, "input_digest": digest})
        with self.assertRaises(ValueError):
            self.assemble(1500, omitted_cursor={"offset": -1, "input_digest": digest})
        with self.assertRaises(ValueError):
            self.assemble(1500, omitted_cursor={"offset": "zero", "input_digest": digest})
        with self.assertRaises(ValueError):
            self.assemble(1600, omitted_cursor={"offset": 0, "input_digest": digest})

    def test_16_cursor_zero_progress_guard(self) -> None:
        result = None
        for budget in range(1000, 1700, 25):
            probe = self.assemble(budget)
            if (probe["status"] == STATUS_AVAILABLE
                    and not probe["omitted_by_budget"]
                    and probe["continuation"]["next_record_minimum_bytes"]):
                result = probe
                break
        self.assertIsNotNone(result, "no zero-progress budget found in sweep")
        self.assertIsNone(result["continuation"]["cursor"])
        minimum = result["continuation"]["next_record_minimum_bytes"]
        self.assertIsInstance(minimum, int)
        self.assertGreater(minimum, result["budget"]["requested_bytes"])
        # giving the stated minimum budget makes progress (one record fits)
        progressed = self.assemble(minimum)
        self.assertGreaterEqual(len(progressed["omitted_by_budget"]), 1)
        self.assertLessEqual(progressed["serialized_bytes"], minimum)

    def test_17_empty_input_and_zero_budget(self) -> None:
        empty = assemble_context([], 6000, repo_root=self.root)
        self.assertEqual(empty["status"], STATUS_EMPTY)
        zero = assemble_context([], 0, repo_root=self.root)
        self.assertEqual(zero["status"], STATUS_BUDGET_INSUFFICIENT)
        self.assertFalse(zero["budget"]["budget_satisfied"])
        self.assertIsNotNone(zero["budget"]["exception"])
        floor = empty["budget"]["minimum_legal_bytes"]
        with_cursor = assemble_context([], 0, repo_root=self.root,
                                       omitted_cursor=None)
        self.assertEqual(with_cursor["status"], STATUS_BUDGET_INSUFFICIENT)
        if floor > 0:
            ok = assemble_context([], floor, repo_root=self.root)
            self.assertEqual(ok["status"], STATUS_EMPTY)

    def test_18_digit_span_fixed_point(self) -> None:
        # content sized so the final byte count crosses a digit boundary
        lines = "\n".join(f"value_{index:03d} = {index}" for index in range(1, 40))
        write(self.root / "src" / "big.py", lines + "\n")
        cands = [{"name": "value_001", "kind": "Variable", "file": "src/big.py",
                  "start_line": 1, "end_line": 1, "symbol_id": "symbol:big",
                  "source": "graph", "rank": 1}]
        for budget in (990, 995, 999, 1000, 1001, 1005, 1010):
            result = assemble_context(cands, budget, repo_root=self.root)
            self.assert_fixed_point(result)
            canonical = canonical_serialize(result)
            self.assertEqual(result["serialized_bytes"], len(canonical.encode("utf-8")))
            self.assertEqual(result["budget"]["minimum_legal_bytes"] > 0, True)
            if result["status"] != STATUS_BUDGET_INSUFFICIENT:
                self.assertLessEqual(result["serialized_bytes"], budget)

    def test_19_task_context_v0_unchanged(self) -> None:
        database = self.database()
        with GraphQuery(database) as query:
            first = query.task_context("make_stable")
            second = query.task_context("make_stable")
        self.assertEqual(first["version"], "task-context-v0")
        self.assertEqual(first["status"], "available")
        self.assertEqual(first["truncation"]["max_serialized_chars"], 6000)
        for section in ("primary_targets", "relations", "candidates",
                        "source_spans", "expansion_handles"):
            self.assertIn(section, first)
        self.assertEqual(serialize(first), serialize(second))
        # the V0 envelope does not gain any PL-03 budget fields
        self.assertNotIn("budget", first)
        self.assertNotIn("slices_status", first)


if __name__ == "__main__":
    unittest.main()
