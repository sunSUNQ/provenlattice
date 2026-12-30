"""PL-04 task-level candidate discovery contract tests.

Covers request-scoped probe reuse and cache-key dimensions, four-mode DB name
discovery dedup and match-level ordering, bounded same-name ambiguity and
candidate-slot separation, candidate_limit / probe-budget independence,
status and graph_facts separation, and actual query_counts.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from provenlattice import retrieval
from provenlattice.graph import full_index
from provenlattice.query import GraphQuery
from provenlattice.retrieval import (
    AMBIGUITY_CANDIDATE_CAP,
    _definition_probe_key,
    discover_names,
    _raw_reference_probe_key,
    extract_terms,
    hybrid_retrieve,
)

MULTI_SRC = """def shared_target(x):
    return x
"""
ORDER_SRC = """def Abcd_Wxyz(x):
    return x

def abcd_wxyz_b(x):
    return x

def abcd_wxyz_very_long_tail(x):
    return x

def x_abcd_wxyz_sub(x):
    return x

def wxyz_component_only(x):
    return x
"""
LIMIT_SRC = (
    "def anchor_symbol(x):\n    return x\n\n"
    + "".join(f"def lim_probe_{index:02d}(x):\n    return x\n\n"
              for index in range(6))
)
CAP_SRC = "".join(f"def cap_target_{index:02d}(x):\n    return x\n\n"
                  for index in range(10))
CAP_TARGETS = [f"cap_target_{index:02d}" for index in range(8)]


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def serialize(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class CountingEngine:
    """Protocol-compatible wrapper around GraphQuery that records raw calls."""

    def __init__(self, query: GraphQuery):
        self.query = query
        self.storage = query.storage
        self.graph_generation = query.graph_generation
        self.definition_calls: list[str] = []
        self.raw_calls: list[dict] = []

    def get_definition(self, name: str) -> dict:
        self.definition_calls.append(name)
        return self.query.get_definition(name)

    def get_raw_references(self, **kwargs) -> dict:
        self.raw_calls.append(dict(kwargs))
        return self.query.get_raw_references(**kwargs)


class FakeStorage:
    def __init__(self, nodes: dict[str, dict] | None = None):
        self.nodes = dict(nodes or {})

    def repository(self) -> dict:
        return {"root_path": ""}

    def rows(self, sql: str, params: tuple = ()) -> list[dict]:
        return []

    def row(self, sql: str, params: tuple = ()) -> dict | None:
        if "FROM nodes WHERE id=?" in sql and params:
            node = self.nodes.get(str(params[0]))
            return dict(node) if node else None
        return None


class FakeEngine:
    def __init__(self, definitions: dict | None = None,
                 raw_references: dict | None = None,
                 nodes: dict[str, dict] | None = None,
                 graph_generation: int = 1):
        self.storage = FakeStorage(nodes)
        self.definitions = dict(definitions or {})
        self.raw_references = dict(raw_references or {})
        self.graph_generation = graph_generation
        self.definition_calls: list[str] = []
        self.raw_calls: list[dict] = []

    def get_definition(self, name: str) -> dict:
        self.definition_calls.append(name)
        value = self.definitions.get(name)
        if callable(value):
            return value(name)
        return value if value is not None else {"data": None}

    def get_raw_references(self, *, raw_name: str | None = None,
                           match: str = "exact", limit: int | None = None,
                           **kwargs) -> dict:
        self.raw_calls.append({"raw_name": raw_name, "match": match,
                               "limit": limit})
        value = self.raw_references.get((raw_name, match))
        if callable(value):
            return value(raw_name, match, limit)
        return value if value is not None else {"data": []}


def node_row(node_id, name: str, *, path: str = "src/mod.py",
             kind: str = "Function", start: int = 1, end: int = 2,
             qualified_name: str | None = None) -> dict:
    return {
        "id": node_id, "name": name, "kind": kind,
        "qualified_name": qualified_name or name, "file_id": None,
        "start_line": start, "end_line": end,
        "metadata": {"path": path} if path else {},
    }


def definition_result(data: dict | None, *, ambiguous: bool = False,
                      candidates: list[dict] | None = None,
                      evidence: list[str] | None = None) -> dict:
    result: dict = {"data": data}
    if ambiguous:
        result["definition_ambiguous"] = True
    if candidates is not None:
        result["definition_candidates"] = candidates
    if evidence is not None:
        result["returned_evidence_ids"] = evidence
    return result


class RetrievalDiscoveryRealGraphTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()

    def tearDown(self) -> None:
        self.temp.cleanup()

    def build_repo(self, files: dict[str, str], *, name: str = "fixture",
                   db_name: str = "graph.db") -> Path:
        root = Path(self.temp.name) / name
        for relative, text in files.items():
            write(root / relative, text)
        database = Path(self.temp.name) / db_name
        full_index(root, database)
        return database

    def test_c0_and_derived_discovery_share_one_probe_and_keep_sources(self) -> None:
        database = self.build_repo({"src/multi.py": MULTI_SRC})
        task = '"shared_tar" "shared_target_loader" "shared_target"'
        with GraphQuery(database) as query:
            engine = CountingEngine(query)
            result = hybrid_retrieve(
                engine, task, identifiers=["shared_target"],
                modes=("identifier",))
        self.assertEqual(engine.definition_calls,
                         ["shared_target", "shared_tar", "shared_target_loader"])
        self.assertEqual([call["raw_name"] for call in engine.raw_calls],
                         ["shared_tar", "shared_target_loader"])
        self.assertEqual(result["status"], "available")
        self.assertEqual([c["name"] for c in result["candidates"]],
                         ["shared_target"])
        candidate = result["candidates"][0]
        self.assertEqual(candidate["entry_source"],
                         ["c0_exact", "db_component", "db_prefix"])
        self.assertEqual(candidate["rank"], 1)
        self.assertTrue(candidate["symbol_id"])
        self.assertEqual([fact["name"] for fact in result["graph_facts"]],
                         ["shared_target"])
        counts = result["query_counts"]
        self.assertEqual(counts["graph_probes"], 5)
        self.assertEqual(counts["graph_probes_definition"], 3)
        self.assertEqual(counts["graph_probes_raw_reference"], 2)
        self.assertEqual(counts["graph_probe_cache_hits"], 2)
        self.assertEqual(counts["graph_probe_budget"], 80)
        self.assertEqual(counts["graph_probe_budget_used"], 4)
        self.assertFalse(counts["graph_probe_budget_exhausted"])
        terms_by_raw = {term["raw"]: term["term_id"] for term in result["terms"]}
        for raw in ("shared_target", "shared_tar", "shared_target_loader"):
            self.assertEqual(result["term_hits"][terms_by_raw[raw]],
                             ["shared_target"])
        target = next(
            record for record in result["name_discovery"]
            if record["probe_type"] == "definition"
            and record["normalized_name"] == "shared_target")
        self.assertEqual(target["best_match_kind"], "exact")
        self.assertEqual(target["match_kinds"],
                         ["exact", "prefix", "substring", "component"])
        self.assertEqual(target["raw_match_kinds"],
                         ["prefix", "substring", "component"])
        self.assertEqual(target["probe"], {
            "executed": True, "cache_hits": 2, "budgeted": False,
            "skipped_by_budget": False})
        self.assertEqual(target["status"], "hit")
        self.assertEqual(target["result"]["symbol_id"], candidate["symbol_id"])
        self.assertEqual(target["result"]["kind"], "Function")
        self.assertEqual(target["result"]["file"], "src/multi.py")
        origins = [source["origin"] for source in target["sources"]]
        self.assertEqual(origins, ["c0", "db_discovered", "db_discovered"])
        self.assertEqual(target["sources"][0]["term_id"],
                         terms_by_raw["shared_target"])
        self.assertEqual(target["sources"][1]["term_id"],
                         terms_by_raw["shared_tar"])
        self.assertEqual(target["sources"][1]["match_kinds"],
                         ["prefix", "substring", "component"])
        self.assertEqual(target["sources"][2]["term_id"],
                         terms_by_raw["shared_target_loader"])
        self.assertEqual(target["sources"][2]["match_kinds"], ["component"])
        with GraphQuery(database) as query:
            again = hybrid_retrieve(
                CountingEngine(query), task, identifiers=["shared_target"],
                modes=("identifier",))
        self.assertEqual(serialize(result), serialize(again))

    def test_discovery_orders_by_match_level_and_dedups_before_cap(self) -> None:
        database = self.build_repo({"src/order.py": ORDER_SRC})
        with GraphQuery(database) as query:
            term = extract_terms('"abcd_wxyz"')["terms"][0]
            discovered = discover_names(query, term)
            self.assertEqual([entry["name"] for entry in discovered],
                             ["Abcd_Wxyz", "abcd_wxyz_b",
                              "abcd_wxyz_very_long_tail",
                              "x_abcd_wxyz_sub", "wxyz_component_only"])
            self.assertEqual([entry["best_match_kind"] for entry in discovered],
                             ["exact", "prefix", "prefix",
                              "substring", "component"])
            self.assertEqual(discovered[0]["match_kinds"],
                             ["exact", "prefix", "substring", "component"])
            self.assertEqual(discovered[0]["raw_match_kinds"],
                             ["exact_ci", "prefix", "substring", "component"])
            engine = CountingEngine(query)
            result = hybrid_retrieve(engine, '"abcd_wxyz"',
                                     modes=("identifier",))
        self.assertEqual([c["name"] for c in result["candidates"]],
                         [entry["name"] for entry in discovered])
        self.assertEqual([c["rank"] for c in result["candidates"]],
                         [1, 2, 3, 4, 5])
        self.assertEqual([c["entry_source"] for c in result["candidates"]],
                         [["db_exact_ci"], ["db_prefix"], ["db_prefix"],
                          ["db_substring"], ["db_component"]])
        self.assertEqual(engine.definition_calls,
                         ["abcd_wxyz", "Abcd_Wxyz", "abcd_wxyz_b",
                          "abcd_wxyz_very_long_tail", "x_abcd_wxyz_sub",
                          "wxyz_component_only"])
        definition_records = [
            record for record in result["name_discovery"]
            if record["probe_type"] == "definition"
            and record["name"] != "abcd_wxyz"]
        self.assertEqual([record["name"] for record in definition_records],
                         [c["name"] for c in result["candidates"]])
        self.assertEqual(
            [record["best_match_kind"] for record in definition_records],
            ["exact", "prefix", "prefix", "substring", "component"])

        cap_database = self.build_repo({"src/cap.py": CAP_SRC},
                                       name="second", db_name="second.db")
        with GraphQuery(cap_database) as query:
            engine = CountingEngine(query)
            capped = hybrid_retrieve(engine, '"cap_target"',
                                     modes=("identifier",))
        names = [candidate["name"] for candidate in capped["candidates"]]
        self.assertEqual(names, CAP_TARGETS)
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(engine.definition_calls,
                         ["cap_target", *CAP_TARGETS])
        self.assertEqual(capped["query_counts"]["graph_probes_definition"], 9)
        self.assertEqual(capped["query_counts"]["graph_probe_cache_hits"], 0)

    def test_candidate_limit_and_probe_budget_are_independent(self) -> None:
        database = self.build_repo({"src/limit.py": LIMIT_SRC})
        expected_calls = ["anchor_symbol", "lim_probe", "lim_probe_00",
                          "lim_probe_01", "lim_probe_02"]
        snapshots = []
        with GraphQuery(database) as query:
            with mock.patch.object(retrieval, "DERIVED_QUERY_BUDGET", 4):
                for limit in (1, 5, 15):
                    engine = CountingEngine(query)
                    result = hybrid_retrieve(
                        engine, '"lim_probe"', identifiers=["anchor_symbol"],
                        modes=("identifier",), limit=limit)
                    self.assertEqual(engine.definition_calls, expected_calls)
                    self.assertEqual(engine.raw_calls, [])
                    counts = result["query_counts"]
                    self.assertEqual(counts["graph_probes"], 5)
                    self.assertEqual(counts["graph_probes_definition"], 5)
                    self.assertEqual(counts["graph_probes_raw_reference"], 0)
                    self.assertEqual(counts["graph_probe_budget"], 4)
                    self.assertEqual(counts["graph_probe_budget_used"], 4)
                    self.assertTrue(counts["graph_probe_budget_exhausted"])
                    names = [c["name"] for c in result["candidates"]]
                    if limit == 1:
                        self.assertEqual(names, ["anchor_symbol"])
                    else:
                        self.assertEqual(names, [
                            "anchor_symbol", "lim_probe_00",
                            "lim_probe_01", "lim_probe_02"])
                    self.assertLessEqual(len(names), limit)
                    snapshots.append(serialize(counts))
                again_engine = CountingEngine(query)
                again = hybrid_retrieve(
                    again_engine, '"lim_probe"', identifiers=["anchor_symbol"],
                    modes=("identifier",), limit=5)
                self.assertEqual(again_engine.definition_calls, expected_calls)
                self.assertEqual([c["name"] for c in again["candidates"]],
                                 ["anchor_symbol", "lim_probe_00",
                                  "lim_probe_01", "lim_probe_02"])
            with mock.patch.object(retrieval, "DERIVED_QUERY_BUDGET", 0):
                engine = CountingEngine(query)
                zero = hybrid_retrieve(
                    engine, '"lim_probe"', identifiers=["anchor_symbol"],
                    modes=("identifier",))
        self.assertEqual(snapshots[0], snapshots[1])
        self.assertEqual(snapshots[1], snapshots[2])
        self.assertEqual(engine.definition_calls, ["anchor_symbol"])
        self.assertEqual([c["name"] for c in zero["candidates"]],
                         ["anchor_symbol"])
        self.assertEqual(zero["query_counts"]["graph_probes"], 1)
        self.assertEqual(zero["query_counts"]["graph_probe_budget"], 0)
        self.assertEqual(zero["query_counts"]["graph_probe_budget_used"], 0)
        self.assertTrue(zero["query_counts"]["graph_probe_budget_exhausted"])
        self.assertEqual([record["name"] for record in zero["name_discovery"]],
                         ["anchor_symbol"])
        self.assertEqual(zero["name_discovery"][0]["probe"]["budgeted"], False)

    def test_request_cache_does_not_persist_across_requests(self) -> None:
        database = self.build_repo({"src/order.py": ORDER_SRC})
        with GraphQuery(database) as query:
            engine = CountingEngine(query)
            first = hybrid_retrieve(engine, '"abcd_wxyz"',
                                    modes=("identifier",))
            second = hybrid_retrieve(engine, '"abcd_wxyz"',
                                     modes=("identifier",))
            self.assertEqual(len(engine.definition_calls), 12)
            self.assertEqual(first["query_counts"], second["query_counts"])
            self.assertEqual(serialize(first), serialize(second))
            engine.graph_generation = 2
            engine.definition_calls.clear()
            hybrid_retrieve(engine, '"abcd_wxyz"', modes=("identifier",))
            self.assertEqual(len(engine.definition_calls), 6)
            path_engine = CountingEngine(query)
            path_result = hybrid_retrieve(
                path_engine, "src/order.py", modes=("path",))
        self.assertEqual(path_engine.definition_calls, [])
        self.assertEqual(path_engine.raw_calls, [])
        self.assertEqual(path_result["name_discovery"], [])
        self.assertEqual(path_result["query_counts"]["graph_probes"], 0)
        self.assertEqual(path_result["query_counts"]["text_queries"], 0)

    def test_probe_cache_keys_distinguish_input_type_snapshot_and_params(self) -> None:
        snapshot_one = ("1", "commit-a")
        snapshot_generation = ("2", "commit-a")
        snapshot_commit = ("1", "commit-b")
        base = _definition_probe_key("Foo", snapshot_one)
        self.assertNotEqual(base, _definition_probe_key("foo", snapshot_one))
        self.assertNotEqual(base,
                            _definition_probe_key("Foo", snapshot_generation))
        self.assertNotEqual(base, _definition_probe_key("Foo", snapshot_commit))
        raw_base = _raw_reference_probe_key("abc", "substring", 50, snapshot_one)
        self.assertNotEqual(
            raw_base, _raw_reference_probe_key("abc", "prefix", 50, snapshot_one))
        self.assertNotEqual(
            raw_base, _raw_reference_probe_key("abc", "substring", 10, snapshot_one))
        self.assertNotEqual(
            raw_base,
            _raw_reference_probe_key("abc", "substring", 50, snapshot_generation))
        self.assertNotEqual(
            raw_base, _raw_reference_probe_key("abcd", "substring", 50, snapshot_one))
        self.assertNotEqual(
            raw_base, _raw_reference_probe_key("abc", "substring", 50, snapshot_commit))

    def test_ambiguous_same_name_does_not_duplicate_slots_or_facts(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "c"
            write(root / "src" / "x.cpp",
                  "int dup_real(int x) { return x; }\n")
            write(root / "src" / "y.cpp",
                  "int dup_real(int x) { return x + 1; }\n")
            database = Path(temp) / "graph.db"
            full_index(root, database)
            with GraphQuery(database) as query:
                engine = CountingEngine(query)
                result = hybrid_retrieve(
                    engine, '"dup_re"', identifiers=["dup_real"],
                    modes=("identifier",))
        self.assertEqual(result["status"], "available")
        self.assertEqual(engine.definition_calls, ["dup_real", "dup_re"])
        self.assertEqual(len(result["ambiguity"]), 1)
        group = result["ambiguity"][0]
        self.assertEqual(group["name"], "dup_real")
        self.assertEqual(group["candidate_count"], 2)
        self.assertFalse(group["truncated"])
        self.assertEqual(len(group["candidates"]), 2)
        self.assertEqual(
            [candidate["name"] for candidate in result["candidates"]],
            ["dup_real"])
        self.assertEqual(result["graph_facts"], [])
        dup_sources = [
            record for record in result["name_discovery"]
            if record["probe_type"] == "definition"
            and record["normalized_name"] == "dup_real"]
        self.assertEqual(len(dup_sources), 1)
        self.assertEqual(dup_sources[0]["probe"]["cache_hits"], 1)
        candidate = result["candidates"][0]
        self.assertEqual(candidate["entry_source"], ["c0_exact", "db_prefix"])


class RetrievalDiscoveryUnitTests(unittest.TestCase):
    def test_ambiguous_candidates_are_bounded_and_carry_location(self) -> None:
        definitions = [
            {"symbol_id": f"sym:{index:02d}", "kind": "Function",
             "qualified_name": f"m{index:02d}.dup_symbol"}
            for index in range(12)]
        nodes = {
            f"sym:{index:02d}": node_row(
                f"sym:{index:02d}", "dup_symbol",
                path=f"src/m{index:02d}.c", start=index + 1, end=index + 2,
                qualified_name=f"m{index:02d}.dup_symbol")
            for index in range(12)}
        engine = FakeEngine(
            definitions={"dup_symbol": definition_result(
                node_row("sym:chosen", "dup_symbol", path="src/chosen.c",
                         qualified_name="chosen.dup_symbol", start=5, end=6),
                ambiguous=True, candidates=definitions, evidence=["ev-1"])},
            nodes=nodes)
        result = hybrid_retrieve(engine, "", identifiers=["dup_symbol"],
                                 modes=("identifier",))
        self.assertEqual(result["status"], "available")
        self.assertEqual(engine.definition_calls, ["dup_symbol"])
        self.assertEqual(result["query_counts"]["graph_probes"], 1)
        self.assertEqual(result["graph_facts"], [])
        self.assertEqual(len(result["candidates"]), 1)
        chosen = result["candidates"][0]
        self.assertEqual(chosen["name"], "dup_symbol")
        self.assertEqual(chosen["symbol_id"], "sym:chosen")
        self.assertEqual(chosen["entry_source"], ["c0_exact"])
        self.assertEqual(len(result["ambiguity"]), 1)
        group = result["ambiguity"][0]
        self.assertEqual(group["name"], "dup_symbol")
        self.assertEqual(group["candidate_count"], 12)
        self.assertTrue(group["truncated"])
        self.assertEqual(group["cap"], AMBIGUITY_CANDIDATE_CAP)
        self.assertEqual(len(group["candidates"]), AMBIGUITY_CANDIDATE_CAP)
        retained = group["candidates"]
        self.assertEqual([item["qualified_name"] for item in retained],
                         [f"m{index:02d}.dup_symbol"
                          for index in range(AMBIGUITY_CANDIDATE_CAP)])
        self.assertEqual([item["symbol_id"] for item in retained],
                         [f"sym:{index:02d}"
                          for index in range(AMBIGUITY_CANDIDATE_CAP)])
        self.assertEqual(retained[0]["file"], "src/m00.c")
        self.assertEqual(retained[0]["start_line"], 1)
        self.assertEqual(retained[0]["end_line"], 2)
        self.assertEqual(retained[0]["kind"], "Function")
        record = next(item for item in result["name_discovery"]
                      if item["probe_type"] == "definition")
        self.assertTrue(record["result"]["definition_ambiguous"])
        self.assertEqual(record["result"]["definition_candidate_count"], 12)
        self.assertTrue(record["result"]["definition_candidates_truncated"])
        again = hybrid_retrieve(
            FakeEngine(
                definitions={"dup_symbol": definition_result(
                    node_row("sym:chosen", "dup_symbol", path="src/chosen.c",
                             qualified_name="chosen.dup_symbol", start=5, end=6),
                    ambiguous=True, candidates=definitions,
                    evidence=["ev-1"])},
                nodes=nodes),
            "", identifiers=["dup_symbol"], modes=("identifier",))
        self.assertEqual(serialize(result), serialize(again))

    def test_different_case_names_are_not_merged(self) -> None:
        engine = FakeEngine(
            definitions={
                "FooBar": definition_result(
                    node_row("sym:upper", "FooBar", path="src/upper.py")),
                "foobar": definition_result(
                    node_row("sym:lower", "foobar", path="src/lower.py")),
            },
            nodes={
                "sym:upper": node_row("sym:upper", "FooBar", path="src/upper.py"),
                "sym:lower": node_row("sym:lower", "foobar", path="src/lower.py"),
            })
        result = hybrid_retrieve(engine, "", identifiers=["FooBar", "foobar"],
                                 modes=("identifier",))
        self.assertEqual(engine.definition_calls, ["FooBar", "foobar"])
        self.assertEqual([c["name"] for c in result["candidates"]],
                         ["FooBar", "foobar"])
        self.assertEqual([f["symbol_id"] for f in result["graph_facts"]],
                         ["sym:upper", "sym:lower"])
        definitions = [record for record in result["name_discovery"]
                       if record["probe_type"] == "definition"]
        self.assertEqual([record["normalized_name"] for record in definitions],
                         ["FooBar", "foobar"])
        self.assertEqual(result["query_counts"]["graph_probe_cache_hits"], 0)

    def test_missing_symbol_id_candidate_is_not_a_graph_fact(self) -> None:
        engine = FakeEngine(definitions={
            "no_id_symbol": definition_result(
                node_row(None, "no_id_symbol", path="src/no_id.py")),
        })
        result = hybrid_retrieve(engine, "", identifiers=["no_id_symbol"],
                                 modes=("identifier",))
        self.assertEqual(result["status"], "available")
        self.assertEqual(len(result["candidates"]), 1)
        self.assertIsNone(result["candidates"][0]["symbol_id"])
        self.assertEqual(result["candidates"][0]["source"], "graph")
        self.assertEqual(result["graph_facts"], [])
        record = next(item for item in result["name_discovery"]
                      if item["probe_type"] == "definition")
        self.assertEqual(record["status"], "hit")
        self.assertIsNone(record["result"]["symbol_id"])
        self.assertEqual(result["query_counts"]["graph_probes"], 1)

    def test_missing_definition_is_not_available_or_fact(self) -> None:
        engine = FakeEngine()
        result = hybrid_retrieve(engine, "", identifiers=["ghost_symbol"],
                                 modes=("identifier",))
        self.assertEqual(engine.definition_calls, ["ghost_symbol"])
        self.assertEqual(result["status"], "empty")
        self.assertEqual(result["candidates"], [])
        self.assertEqual(result["graph_facts"], [])
        self.assertEqual(result["ambiguity"], [])
        record = next(item for item in result["name_discovery"]
                      if item["probe_type"] == "definition")
        self.assertEqual(record["status"], "not_found")
        self.assertEqual(record["result"], None)
        self.assertEqual(record["probe"]["executed"], True)
        counts = result["query_counts"]
        self.assertEqual(counts["graph_probes"], 1)
        self.assertEqual(counts["graph_probes_definition"], 1)
        self.assertEqual(counts["graph_probe_budget_used"], 0)
        self.assertFalse(counts["graph_probe_budget_exhausted"])

    def test_weak_raw_reference_candidate_is_not_a_graph_fact(self) -> None:
        raw = {"data": [{"status": "resolved",
                         "candidate_symbols": ["sym:weak"]}]}
        engine = FakeEngine(
            raw_references={("weak_term", "substring"): raw},
            nodes={"sym:weak": node_row("sym:weak", "weak_target",
                                        path="src/weak.py", start=3, end=4)})
        result = hybrid_retrieve(engine, '"weak_term"', modes=("identifier",))
        self.assertEqual(result["status"], "available")
        self.assertEqual([c["name"] for c in result["candidates"]],
                         ["weak_target"])
        candidate = result["candidates"][0]
        self.assertEqual(candidate["entry_source"], ["weak_raw_reference"])
        self.assertEqual(candidate["symbol_id"], "sym:weak")
        self.assertEqual(result["graph_facts"], [])
        raw_record = next(item for item in result["name_discovery"]
                          if item["probe_type"] == "raw_reference")
        self.assertEqual(raw_record["status"], "hit")
        self.assertEqual(raw_record["best_match_kind"], "substring")
        self.assertEqual(raw_record["result"]["symbol_ids"], ["sym:weak"])
        counts = result["query_counts"]
        self.assertEqual(counts["graph_probes"], 2)
        self.assertEqual(counts["graph_probes_definition"], 1)
        self.assertEqual(counts["graph_probes_raw_reference"], 1)
        self.assertEqual(counts["graph_probe_budget_used"], 2)

        missing_node_engine = FakeEngine(
            raw_references={("weak_term", "substring"): raw})
        missing = hybrid_retrieve(missing_node_engine, '"weak_term"',
                                  modes=("identifier",))
        self.assertEqual(missing["status"], "empty")
        self.assertEqual(missing["candidates"], [])
        self.assertEqual(missing["graph_facts"], [])
        self.assertEqual(missing["query_counts"]["graph_probes"], 2)

        unresolved_engine = FakeEngine(raw_references={
            ("weak_term", "substring"): {
                "data": [{"status": "unresolved", "candidate_symbols": []}]}})
        unresolved = hybrid_retrieve(unresolved_engine, '"weak_term"',
                                     modes=("identifier",))
        self.assertEqual(unresolved["status"], "empty")
        self.assertEqual(unresolved["graph_facts"], [])
        unresolved_record = next(
            item for item in unresolved["name_discovery"]
            if item["probe_type"] == "raw_reference")
        self.assertEqual(unresolved_record["status"], "unresolved")
        self.assertEqual(unresolved_record["result"]["symbol_ids"], [])
        self.assertEqual(unresolved_record["result"]["unresolved_count"], 1)

    def test_plain_terms_never_issue_semantic_probes(self) -> None:
        engine = FakeEngine()
        result = hybrid_retrieve(engine, "stable output buffer mode",
                                 modes=("identifier",))
        self.assertEqual(engine.definition_calls, [])
        self.assertEqual(engine.raw_calls, [])
        self.assertEqual(result["status"], "empty")
        self.assertEqual(result["name_discovery"], [])
        self.assertEqual(result["query_counts"]["graph_probes"], 0)


if __name__ == "__main__":
    unittest.main()
