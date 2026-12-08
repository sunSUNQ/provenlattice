"""Acceptance tests for Skill API V1 Fact Slice integration (Issue #179).

Each test method names the frozen acceptance item it evidences (F01-F28).
"""

import copy
import inspect
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from decimal import Decimal
from pathlib import Path
from unittest import mock

from provenlattice.evidence_projection import ir, ir_v2, skill_api
from provenlattice.evidence_projection.skill_api import (
    _FactSliceDigestError,
    list_skill_capabilities,
    resolve_evidence,
    resolve_fact_slice,
)
from provenlattice.fact_slice import (
    FACT_KINDS,
    SELECTOR_KINDS,
    FactSliceBudget,
    FactSliceError,
)
from provenlattice.graph import full_index


ROOT = Path(__file__).resolve().parents[1]

SOURCE = """\
def bar():
    return 1


def foo():
    return bar()
"""


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@dataclass
class _Record:
    value: int


class SkillAPIFactSliceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "repo"
        write(self.root / "pkg" / "a.py", SOURCE)
        self.database = Path(self.temp.name) / "graph.db"
        full_index(self.root, self.database)
        with skill_api._FACT_SLICE_LOCK:
            skill_api._FACT_SLICE_ORIGINS.clear()

    def tearDown(self) -> None:
        with skill_api._FACT_SLICE_LOCK:
            skill_api._FACT_SLICE_ORIGINS.clear()
        self.temp.cleanup()

    # -- helpers ---------------------------------------------------------

    def build(self, symbol: str = "foo", **kwargs):
        return resolve_fact_slice(
            self.root, self.database,
            selector={"kind": "symbol", "symbol": symbol}, **kwargs)

    def identity(self) -> tuple[str, int]:
        from provenlattice.storage import SQLiteStorage

        with SQLiteStorage(self.database) as storage:
            repository = storage.repository()
            self.assertIsNotNone(repository)
            repo_id = str(repository["repo_id"])
            return repo_id, int(storage.current_generation(repo_id))

    def bump_generation(self) -> None:
        connection = sqlite3.connect(self.database)
        try:
            connection.execute(
                "UPDATE repositories SET current_generation = current_generation + 1")
            connection.commit()
        finally:
            connection.close()

    def fake_slice(
        self, internal: dict, selector: dict | None = None, *,
        coverage_status: str = "ok",
    ) -> dict:
        repo_id, generation = self.identity()
        return {
            "slice_id": "fs:fake",
            "run": {
                "code_revision": "rev",
                "engine_version": "1.8.0",
                "db_snapshot_identity": f"{repo_id}:{generation}",
                "generation": generation,
            },
            "selector": selector or {
                "kind": "defect_candidate",
                "candidate_ids": ["C1"],
                "defect_type": "race_condition",
            },
            "facts": [],
            "relations": [],
            "locations": [],
            "provenance": [],
            "coverage": {"status": coverage_status},
            "limitations": [],
            "truncation": {"truncated": False, "critical_path_truncated": False},
            "budget_usage": {"facts": 0, "build_ms": 0.0, "serialization_ms": 0.0},
            "candidate_coverage": {},
            "_internal": internal,
        }

    def assert_envelope(self, value, status, error=None, keeps_slice=False) -> None:
        self.assertEqual(value["status"], status)
        self.assertEqual(value["error"], error)
        self.assertTrue(value["reason"] or error)
        self.assertEqual(value["slice"] is not None, keeps_slice)
        self.assertIsNone(value["ir"])

    # -- F01-F12 ---------------------------------------------------------

    def test_f01_build_symbol_and_file_slices(self) -> None:
        symbol = self.build()
        self.assertEqual(symbol["status"], "ok")
        self.assertEqual(symbol["slice_version"], "v1")
        self.assertTrue(symbol["slice"]["facts"])
        self.assertTrue(symbol["slice_token"])
        self.assertIsNone(symbol["ir"])
        self.assertIsNone(symbol["ir_version"])
        file_slice = resolve_fact_slice(
            self.root, self.database,
            selector={"kind": "file", "path": "pkg/a.py"})
        self.assertEqual(file_slice["status"], "ok")
        self.assertTrue(file_slice["slice"]["facts"])
        self.assertTrue(file_slice["slice_token"])

    def test_f01_default_database_path_is_derived_from_case(self) -> None:
        default_repo = Path(self.temp.name) / "default-repo"
        write(default_repo / "pkg" / "a.py", SOURCE)
        default_database = default_repo / ".provenlattice" / "codegraph.db"
        full_index(default_repo, default_database)
        built = resolve_fact_slice(
            default_repo, None,
            selector={"kind": "symbol", "symbol": "foo"})
        self.assertEqual(built["status"], "ok")
        reused = resolve_fact_slice(
            default_repo, None,
            slice=built["slice"], slice_token=built["slice_token"])
        self.assertEqual(reused["status"], "ok")

    def test_f02_ir_v1_explicit_conversion(self) -> None:
        fixture = (ROOT / "src" / "provenlattice" / "evidence_projection"
                   / "fixtures" / "race_factbundle_v2_1.json")
        bundle = json.loads(fixture.read_text(encoding="utf-8"))
        slice_value = self.fake_slice({"factbundle": bundle})
        with mock.patch(
                "provenlattice.fact_slice.build_fact_slice",
                return_value=slice_value):
            result = resolve_fact_slice(
                self.root, self.database,
                selector={"kind": "defect_candidate", "candidate_ids": ["C1"],
                          "defect_type": "race_condition"},
                ir_version="1")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["error"], None)
        self.assertEqual(result["ir_version"], "1")
        self.assertEqual(ir.validate_evidence_ir_v1(result["ir"]), [])

    def test_f03_ir_v2_explicit_conversion(self) -> None:
        record = {
            "defect_type": "race_condition",
            "file_path": "pkg/a.py",
            "status": "available",
            "reason": None,
            "missing": {},
            "concurrency_context": {
                "thread_entry_points": [], "spawns": [], "joins": [],
                "spawn_join_pairs": [], "resource_lifetime": [],
                "may_parallel": [], "missing_evidence": [], "capability_gaps": [],
            },
            "access_lockset": {"access_locksets": [], "relations": [], "coverage": {}},
            "call_relation": {"call_relations": [], "provenance": {}},
            "deref_resolution": {"deref_resolves_to": [], "same_storage": [],
                                 "coverage": {}},
            "baseline_bundle": None,
            "enable_deref": False,
            "error": None,
        }
        slice_value = self.fake_slice({"ir_v2_input": record},
                                      selector={"kind": "file", "path": "pkg/a.py"})
        with mock.patch(
                "provenlattice.fact_slice.build_fact_slice",
                return_value=slice_value):
            result = resolve_fact_slice(
                self.root, self.database,
                selector={"kind": "file", "path": "pkg/a.py"},
                ir_version="2")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["error"], None)
        self.assertEqual(result["ir_version"], "2")
        self.assertEqual(ir_v2.validate_evidence_ir_v2(result["ir"]), [])

    def test_f04_no_ir_returns_slice_only(self) -> None:
        result = self.build()
        self.assertIsNotNone(result["slice"])
        self.assertIsNone(result["ir"])
        self.assertIsNone(result["ir_version"])

    def test_f05_reuse_never_calls_builder_or_fact_query(self) -> None:
        built = self.build()
        with mock.patch(
                "provenlattice.fact_slice.build_fact_slice",
                side_effect=AssertionError("builder must not run")) as builder, \
                mock.patch(
                    "provenlattice.fact_slice.query_defect_candidates",
                    side_effect=AssertionError("defect query must not run")) as query, \
                mock.patch(
                    "provenlattice.fact_slice.query_analysis",
                    side_effect=AssertionError("analysis query must not run")) as analysis, \
                mock.patch(
                    "provenlattice.fact_slice.GraphQuery",
                    side_effect=AssertionError("graph query must not run")) as graph, \
                mock.patch(
                    "provenlattice.fact_slice.ir_v2_source.assemble_ir_v2_input",
                    side_effect=AssertionError("IR V2 source must not run")) as v2_source:
            reused = resolve_fact_slice(
                self.root, self.database,
                slice=built["slice"], slice_token=built["slice_token"])
        self.assertFalse(builder.called)
        self.assertFalse(query.called)
        self.assertFalse(analysis.called)
        self.assertFalse(graph.called)
        self.assertFalse(v2_source.called)
        self.assertEqual(reused["status"], built["slice"]["coverage"]["status"])
        self.assertEqual(reused["slice"], built["slice"])
        self.assertEqual(reused["slice_token"], built["slice_token"])

    def test_f06_missing_or_forged_token_is_rejected(self) -> None:
        built = self.build()
        missing = resolve_fact_slice(
            self.root, self.database, slice=built["slice"])
        self.assert_envelope(missing, "invalid_request", "slice_token_required")
        forged = resolve_fact_slice(
            self.root, self.database,
            slice=built["slice"], slice_token="forged-token-value")
        self.assert_envelope(forged, "invalid_request", "slice_token_unknown")

    def test_f07_evicted_token_is_rejected(self) -> None:
        original = skill_api._FACT_SLICE_REGISTRY_MAX
        skill_api._FACT_SLICE_REGISTRY_MAX = 1
        try:
            first = self.build("foo")
            self.build("bar")
            self.assertIsNone(
                skill_api._fact_slice_get_origin(first["slice_token"]))
            result = resolve_fact_slice(
                self.root, self.database,
                slice=first["slice"], slice_token=first["slice_token"])
        finally:
            skill_api._FACT_SLICE_REGISTRY_MAX = original
        self.assert_envelope(result, "invalid_request", "slice_token_unknown")

    def test_f08_tampered_facts_are_rejected(self) -> None:
        built = self.build()
        tampered = copy.deepcopy(built["slice"])
        tampered["facts"].append({"fact_id": "tampered"})
        with mock.patch(
                "provenlattice.fact_slice.build_fact_slice",
                side_effect=AssertionError("builder must not run")) as builder:
            result = resolve_fact_slice(
                self.root, self.database,
                slice=tampered, slice_token=built["slice_token"])
        self.assertFalse(builder.called)
        self.assert_envelope(result, "invalid_request", "slice_content_mismatch")

    def test_f09_digest_covers_every_semantic_field(self) -> None:
        built = self.build()

        def mutate_facts(value):
            value["facts"].append({"fact_id": "tampered"})

        def mutate_relations(value):
            value["relations"].append({"relation_id": "tampered"})

        def mutate_locations(value):
            value["locations"].append({"file": "pkg/a.py", "start_line": 1,
                                       "end_line": 1})

        def mutate_provenance(value):
            value["provenance"].append({"source": "tampered"})

        def mutate_coverage(value):
            value["coverage"]["status"] = "partial"

        def mutate_limitations(value):
            value["limitations"].append("tampered")

        def mutate_truncation(value):
            value["truncation"]["truncated"] = True

        def mutate_candidate_coverage(value):
            value["candidate_coverage"]["C9"] = {"status": "omitted"}

        def mutate_run(value):
            value["run"]["engine_version"] = "9.9.9"

        def mutate_selector(value):
            value["selector"]["tampered"] = True

        def mutate_internal(value):
            value["_internal"]["tampered"] = True

        def mutate_budget_usage(value):
            value["budget_usage"]["facts"] = 999

        def mutate_unknown_top_level(value):
            value["diagnostics"] = {"tampered": True}

        mutations = {
            "facts": mutate_facts,
            "relations": mutate_relations,
            "locations": mutate_locations,
            "provenance": mutate_provenance,
            "coverage": mutate_coverage,
            "limitations": mutate_limitations,
            "truncation": mutate_truncation,
            "candidate_coverage": mutate_candidate_coverage,
            "run": mutate_run,
            "selector": mutate_selector,
            "_internal": mutate_internal,
            "budget_usage": mutate_budget_usage,
            "unknown_top_level": mutate_unknown_top_level,
        }
        for name, mutate in mutations.items():
            with self.subTest(field=name):
                tampered = copy.deepcopy(built["slice"])
                mutate(tampered)
                result = resolve_fact_slice(
                    self.root, self.database,
                    slice=tampered, slice_token=built["slice_token"])
                self.assert_envelope(
                    result, "invalid_request", "slice_content_mismatch")

    def test_f10_digest_is_repeatable_and_cross_process_stable(self) -> None:
        built = self.build()
        payload = json.loads(json.dumps(built["slice"]))
        digests = [skill_api._fact_slice_content_digest(payload) for _ in range(3)]
        self.assertEqual(len(set(digests)), 1)
        timing_variant = copy.deepcopy(payload)
        timing_variant["budget_usage"]["build_ms"] = 123.456
        timing_variant["budget_usage"]["serialization_ms"] = 789.0
        self.assertEqual(
            skill_api._fact_slice_content_digest(timing_variant), digests[0])
        timing_variant["budget_usage"]["facts"] = 999
        self.assertNotEqual(
            skill_api._fact_slice_content_digest(timing_variant), digests[0])
        script = (
            "import json,sys;"
            "from provenlattice.evidence_projection.skill_api "
            "import _fact_slice_content_digest as digest;"
            "print(digest(json.load(sys.stdin)))"
        )
        environment = dict(os.environ)
        source = str(ROOT / "src")
        existing = environment.get("PYTHONPATH")
        environment["PYTHONPATH"] = (
            source + (os.pathsep + existing if existing else ""))
        completed = subprocess.run(
            [sys.executable, "-c", script],
            input=json.dumps(payload), text=True, encoding="utf-8",
            capture_output=True, timeout=120, env=environment)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout.strip(), digests[0])

    def test_f11_canonical_serialization_rules(self) -> None:
        canonical = skill_api._fact_slice_canonical_json
        self.assertEqual(
            canonical({"a": 1, "b": 2}), canonical({"b": 2, "a": 1}))
        self.assertEqual(
            canonical({"é": 1}), canonical({"é": 1}))
        self.assertNotEqual(canonical(True), canonical(1))
        self.assertNotEqual(canonical(None), canonical(""))
        self.assertNotEqual(canonical({"a": None}), canonical({}))
        self.assertEqual(canonical(-0.0), canonical(0.0))
        self.assertEqual(canonical(0.1), canonical(0.1))
        for value, code in ((float("nan"), "digest_non_finite_number"),
                            (float("inf"), "digest_non_finite_number")):
            with self.subTest(value=value):
                with self.assertRaises(_FactSliceDigestError) as context:
                    canonical(value)
                self.assertEqual(context.exception.code, code)
        with self.assertRaises(_FactSliceDigestError) as context:
            canonical("\ud800")
        self.assertEqual(context.exception.code, "digest_invalid_string")
        with self.assertRaises(_FactSliceDigestError) as context:
            canonical({"é": 1, "é": 2})
        self.assertEqual(context.exception.code, "digest_duplicate_key")

    def test_f12_internal_non_json_types_fail_closed(self) -> None:
        samples = [
            set(), b"bytes", Path("x"), (1, 2), Decimal("1.0"), _Record(1),
        ]
        for sample in samples:
            with self.subTest(sample=type(sample).__name__):
                payload = {"slice_id": "fs:x", "_internal": {"value": sample}}
                with self.assertRaises(_FactSliceDigestError) as context:
                    skill_api._fact_slice_content_digest(payload)
                self.assertEqual(context.exception.code, "digest_unsupported_type")
        built = self.build()
        tampered = copy.deepcopy(built["slice"])
        tampered["_internal"] = {"value": {1, 2}}
        result = resolve_fact_slice(
            self.root, self.database,
            slice=tampered, slice_token=built["slice_token"])
        self.assert_envelope(result, "invalid_request", "digest_unsupported_type")

    # -- F13-F24 ---------------------------------------------------------

    def test_f13_parameter_conflicts_fail_closed(self) -> None:
        built = self.build()
        conflicts = [
            {"selector": {"kind": "symbol", "symbol": "foo"}},
            {"kinds": ("graph",)},
            {"budget": {}},
            {"run_context": {}},
        ]
        for extra in conflicts:
            with self.subTest(extra=extra):
                result = resolve_fact_slice(
                    self.root, self.database,
                    slice=built["slice"], slice_token=built["slice_token"],
                    **extra)
                self.assert_envelope(
                    result, "invalid_request", "slice_parameter_conflict")
        without_slice = resolve_fact_slice(
            self.root, self.database,
            selector={"kind": "symbol", "symbol": "foo"},
            slice_token=built["slice_token"])
        self.assert_envelope(
            without_slice, "invalid_request", "slice_parameter_conflict")

    def test_f14_cross_repository_reuse_is_rejected(self) -> None:
        built = self.build()
        repo_id, generation = self.identity()
        with mock.patch.object(
                skill_api, "_fact_slice_repo_state",
                return_value=(repo_id + "-other", generation)):
            result = resolve_fact_slice(
                self.root, self.database,
                slice=built["slice"], slice_token=built["slice_token"])
        self.assert_envelope(result, "invalid_request", "repo_mismatch")

    def test_f15_cross_database_reuse_is_rejected(self) -> None:
        built = self.build()
        other_database = Path(self.temp.name) / "copy.db"
        shutil.copy2(self.database, other_database)
        result = resolve_fact_slice(
            self.root, other_database,
            slice=built["slice"], slice_token=built["slice_token"])
        self.assert_envelope(result, "invalid_request", "database_mismatch")

    def test_f16_cross_case_reuse_is_rejected(self) -> None:
        built = self.build()
        other_case = Path(self.temp.name) / "other-case"
        result = resolve_fact_slice(
            other_case, self.database,
            slice=built["slice"], slice_token=built["slice_token"])
        self.assert_envelope(result, "invalid_request", "case_mismatch")

    def test_f17_equivalent_database_paths_reuse_successfully(self) -> None:
        built = self.build()
        original_cwd = os.getcwd()
        try:
            os.chdir(self.temp.name)
            relative_case = os.path.relpath(self.root, os.getcwd())
            relative_database = os.path.relpath(self.database, os.getcwd())
            result = resolve_fact_slice(
                relative_case, relative_database,
                slice=built["slice"], slice_token=built["slice_token"])
        finally:
            os.chdir(original_cwd)
        self.assertEqual(result["status"], "ok")
        dotted_database = os.path.join(
            os.path.dirname(str(self.database)), ".", os.path.basename(str(self.database)))
        result = resolve_fact_slice(
            self.root, dotted_database,
            slice=built["slice"], slice_token=built["slice_token"])
        self.assertEqual(result["status"], "ok")
        link = Path(self.temp.name) / "link.db"
        try:
            os.symlink(self.database, link)
        except (OSError, NotImplementedError):
            link = None
        if link is not None:
            result = resolve_fact_slice(
                self.root, link,
                slice=built["slice"], slice_token=built["slice_token"])
            self.assertEqual(result["status"], "ok")
        if os.name == "nt":
            for case_value, database_value in (
                    (str(self.root).upper(), str(self.database).upper()),
                    (str(self.root).replace("\\", "/"),
                     str(self.database).replace("\\", "/"))):
                with self.subTest(case=case_value, database=database_value):
                    result = resolve_fact_slice(
                        case_value, database_value,
                        slice=built["slice"], slice_token=built["slice_token"])
                    self.assertEqual(result["status"], "ok")
        for result in (
            resolve_fact_slice(
                b"repo", self.database,
                slice=built["slice"], slice_token=built["slice_token"]),
            resolve_fact_slice(
                b"repo", self.database,
                selector={"kind": "symbol", "symbol": "foo"}),
        ):
            self.assert_envelope(result, "invalid_request", "path_must_be_str")

    def test_f18_concurrent_build_and_reuse_do_not_cross_talk(self) -> None:
        def worker(index: int):
            built = self.build("foo" if index % 2 else "bar")
            reused = resolve_fact_slice(
                self.root, self.database,
                slice=built["slice"], slice_token=built["slice_token"])
            return built["slice"]["slice_id"], built["slice_token"], reused

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(worker, range(12)))
        self.assertEqual(len({token for _, token, _ in results}), 12)
        for slice_id, token, reused in results:
            self.assertIn(reused["status"], ("ok", "partial"))
            self.assertEqual(reused["slice"]["slice_id"], slice_id)
            self.assertEqual(reused["slice_token"], token)
            self.assertIsNone(reused["error"])

    def test_f19_generation_change_before_reuse_is_stale(self) -> None:
        built = self.build()
        self.bump_generation()
        result = resolve_fact_slice(
            self.root, self.database,
            slice=built["slice"], slice_token=built["slice_token"],
            ir_version="1")
        self.assertEqual(result["status"], "stale")
        self.assertEqual(result["error"], "generation_changed")
        self.assertEqual(result["reason"], "generation_changed")
        self.assertIsNotNone(result["slice"])
        self.assertIsNone(result["ir"])
        repo_id, generation = self.identity()
        with mock.patch.object(
                skill_api, "_fact_slice_repo_state",
                return_value=(repo_id, generation + 1)):
            built = self.build()
        self.assertEqual(built["status"], "stale")
        self.assertEqual(built["error"], "generation_changed")
        self.assertIsNotNone(built["slice"])
        self.assertIsNone(built["ir"])

    def test_f20_generation_change_during_ir_conversion_is_stale(self) -> None:
        built = self.build()
        calls = []

        def fake_map(slice_value, ir_version, run_context):
            self.bump_generation()
            calls.append(ir_version)
            return {"fake": "converted-ir"}, None, None

        with mock.patch.object(
                skill_api, "_fact_slice_map_ir", side_effect=fake_map):
            result = resolve_fact_slice(
                self.root, self.database,
                slice=built["slice"], slice_token=built["slice_token"],
                ir_version="1")
        self.assertEqual(calls, ["1"])
        self.assertEqual(result["status"], "stale")
        self.assertEqual(result["error"], "generation_changed")
        self.assertIsNotNone(result["slice"])
        self.assertIsNone(result["ir"])

    def test_f21_unreadable_generation_is_not_success(self) -> None:
        with mock.patch.object(
                skill_api, "_fact_slice_repo_state", return_value=(None, None)):
            built = self.build()
        self.assertEqual(built["status"], "not_built")
        self.assertEqual(built["error"], "repo_id_unavailable")
        self.assertIsNotNone(built["slice"])
        self.assertIsNone(built["ir"])
        reusable = self.build()
        repo_id, generation = self.identity()

        def fake_map(slice_value, ir_version, run_context):
            return {"fake": "converted-ir"}, None, None

        with mock.patch.object(
                skill_api, "_fact_slice_map_ir", side_effect=fake_map), \
                mock.patch.object(
                    skill_api, "_fact_slice_repo_state",
                    side_effect=[(repo_id, generation), (None, None)]):
            after_ir = resolve_fact_slice(
                self.root, self.database,
                slice=reusable["slice"], slice_token=reusable["slice_token"],
                ir_version="1")
        self.assertEqual(after_ir["status"], "not_built")
        self.assertEqual(after_ir["error"], "generation_unavailable")
        self.assertIsNotNone(after_ir["slice"])
        self.assertIsNone(after_ir["ir"])
        os.remove(self.database)
        result = resolve_fact_slice(
            self.root, self.database,
            slice=reusable["slice"], slice_token=reusable["slice_token"])
        self.assertEqual(result["status"], "not_built")
        self.assertEqual(result["error"], "generation_unavailable")
        self.assertIsNotNone(result["slice"])
        self.assertIsNone(result["ir"])

    def test_f22_unsupported_ir_is_explicit(self) -> None:
        built = self.build()
        result = resolve_fact_slice(
            self.root, self.database,
            slice=built["slice"], slice_token=built["slice_token"],
            ir_version="1")
        self.assertEqual(result["status"], "unsupported_only")
        self.assertEqual(result["error"], "ir_not_supported")
        self.assertIsNotNone(result["slice"])
        self.assertIsNone(result["ir"])
        built_with_ir = self.build(ir_version="2")
        self.assertEqual(built_with_ir["status"], "unsupported_only")
        self.assertEqual(built_with_ir["error"], "ir_not_supported")
        self.assertIsNotNone(built_with_ir["slice"])
        self.assertIsNone(built_with_ir["ir"])

    def test_f22_unsupported_coverage_with_valid_ir_withholds_ir(self) -> None:
        fixture = (ROOT / "src" / "provenlattice" / "evidence_projection"
                   / "fixtures" / "race_factbundle_v2_1.json")
        bundle = json.loads(fixture.read_text(encoding="utf-8"))
        slice_value = self.fake_slice(
            {"factbundle": bundle}, coverage_status="unsupported_only")
        with mock.patch(
                "provenlattice.fact_slice.build_fact_slice",
                return_value=slice_value):
            result = resolve_fact_slice(
                self.root, self.database,
                selector={"kind": "defect_candidate", "candidate_ids": ["C1"],
                          "defect_type": "race_condition"},
                ir_version="1")
        self.assertEqual(result["status"], "unsupported_only")
        self.assertEqual(result["error"], "ir_not_supported")
        self.assertIsNotNone(result["slice"])
        self.assertIsNone(result["ir"])

    def test_f22_ir_transformer_status_codes_are_preserved(self) -> None:
        built = self.build()
        for code, status in (("stale", "stale"), ("timeout", "timeout"),
                             ("unsupported", "unsupported_only")):
            with self.subTest(code=code), mock.patch(
                    "provenlattice.fact_slice.slice_to_ir_v1",
                    side_effect=FactSliceError(code, code)):
                result = resolve_fact_slice(
                    self.root, self.database,
                    slice=built["slice"], slice_token=built["slice_token"],
                    ir_version="1")
            self.assertEqual(result["status"], status)
            self.assertEqual(result["error"], code)
            self.assertIsNotNone(result["slice"])
            self.assertIsNone(result["ir"])

    def test_f23_conversion_and_validation_failures_keep_slice(self) -> None:
        built = self.build()
        with mock.patch(
                "provenlattice.fact_slice.slice_to_ir_v1",
                side_effect=FactSliceError("ir_validation_failed", "bad IR")):
            invalid = resolve_fact_slice(
                self.root, self.database,
                slice=built["slice"], slice_token=built["slice_token"],
                ir_version="1")
        self.assertEqual(invalid["status"], "failed")
        self.assertEqual(invalid["error"], "ir_validation_failed")
        self.assertIsNotNone(invalid["slice"])
        self.assertIsNone(invalid["ir"])
        with mock.patch(
                "provenlattice.fact_slice.slice_to_ir_v1",
                side_effect=RuntimeError("boom")):
            broken = resolve_fact_slice(
                self.root, self.database,
                slice=built["slice"], slice_token=built["slice_token"],
                ir_version="1")
        self.assertEqual(broken["status"], "failed")
        self.assertEqual(broken["error"], "ir_conversion_failed")
        self.assertIsNotNone(broken["slice"])
        self.assertIsNone(broken["ir"])

    def test_f24_manifest_discloses_fact_slice_without_changing_old_keys(self) -> None:
        capabilities = list_skill_capabilities()
        self.assertEqual(capabilities["manifest_version"], "1")
        self.assertEqual(
            set(capabilities),
            {"manifest_version", "ir_versions_supported", "ir_v2",
             "defect_types", "anchor_semantics", "status_semantics",
             "fact_slice", "candidate_suggest"})
        self.assertEqual(capabilities["ir_versions_supported"], ["1", "2"])
        fact_slice = capabilities["fact_slice"]
        self.assertEqual(fact_slice["manifest_version"], "1")
        self.assertEqual(fact_slice["slice_versions_supported"], ["v1"])
        self.assertEqual(fact_slice["ir_versions_supported"], ["1", "2"])
        self.assertEqual(
            fact_slice["selectors"],
            ["symbol", "file", "defect_candidate", "scope"])
        self.assertEqual(
            fact_slice["kinds"], ["graph", "analysis", "defect", "evidence"])
        self.assertEqual(fact_slice["budget_defaults"], {
            "max_facts": 20, "max_relations": 12, "max_locations": 20,
            "max_payload_bytes": 16384, "max_candidates": 50, "max_files": 20,
        })
        self.assertEqual(
            fact_slice["budget_defaults"], asdict(FactSliceBudget()))
        self.assertEqual(
            set(fact_slice["selectors"]), set(SELECTOR_KINDS))
        self.assertEqual(set(fact_slice["kinds"]), set(FACT_KINDS))
        self.assertTrue(fact_slice["reuse"]["requires_slice_token"])
        self.assertEqual(
            fact_slice["reuse"]["validates"],
            ["case_workdir", "database", "repo_id", "generation"])
        candidate_suggest = capabilities["candidate_suggest"]
        self.assertEqual(candidate_suggest["manifest_version"], "1")
        self.assertEqual(candidate_suggest["suggest_versions_supported"], ["v1"])
        self.assertEqual(
            candidate_suggest["verdicts"], ["CONFIRM", "REFUTE", "DEFER"])
        self.assertEqual(
            candidate_suggest["candidate_sources"],
            ["query_result", "candidates"])
        self.assertEqual(
            candidate_suggest["refutation_source"],
            "coverage.disqualified_evidence")
        self.assertTrue(candidate_suggest["slice_reuse"]["requires_slice_token"])
        self.assertEqual(
            candidate_suggest["slice_reuse"]["validates"],
            ["case_workdir", "database", "repo_id", "generation"])

    # -- F25-F28 ---------------------------------------------------------

    def test_f25_existing_evidence_api_signature_is_unchanged(self) -> None:
        parameters = list(inspect.signature(resolve_evidence).parameters)
        self.assertEqual(parameters, [
            "case_workdir", "database", "defect_type", "target_symbols",
            "run_context", "ir_version", "enable_deref", "file_path", "kwargs",
        ])
        signature = inspect.signature(resolve_evidence)
        self.assertEqual(signature.parameters["ir_version"].default, "1")
        self.assertIn("resolve_fact_slice", skill_api.__all__)
        self.assertIn("resolve_evidence", skill_api.__all__)

    def test_f26_additive_rollback_surface(self) -> None:
        capabilities = list_skill_capabilities()
        self.assertEqual(
            set(capabilities) - {"fact_slice", "candidate_suggest"},
            {"manifest_version", "ir_versions_supported", "ir_v2",
             "defect_types", "anchor_semantics", "status_semantics"})
        self.assertEqual(
            inspect.signature(resolve_evidence).parameters["ir_version"].default,
            "1")
        built = self.build()
        self.assertEqual(built["status"], "ok")
        self.assertTrue(built["slice"])

    def test_f27_token_and_registry_lifecycle(self) -> None:
        self.assertEqual(skill_api._FACT_SLICE_REGISTRY_MAX, 256)
        self.assertIsInstance(
            skill_api._FACT_SLICE_LOCK, type(threading.RLock()))
        first = self.build("foo")
        second = self.build("bar")
        token = first["slice_token"]
        self.assertNotEqual(token, second["slice_token"])
        self.assertRegex(token, r"^[A-Za-z0-9_-]{32,}$")
        self.assertNotIn(token, first["slice"]["slice_id"])
        origin = skill_api._fact_slice_get_origin(token)
        self.assertEqual(set(origin), {
            "case_workdir", "database", "repo_id", "generation",
            "slice_id", "content_digest"})
        self.assertTrue(origin["content_digest"].startswith("sha256:"))
        self.assertNotIn("facts", origin)
        self.assertNotIn("slice", origin)
        self.assertNotIn("_internal", origin)
        self.assertIsInstance(origin["generation"], int)
        original = skill_api._FACT_SLICE_REGISTRY_MAX
        skill_api._FACT_SLICE_REGISTRY_MAX = 2
        try:
            a = self.build("foo")
            b = self.build("bar")
            self.assertIsNotNone(
                skill_api._fact_slice_get_origin(a["slice_token"]))
            c = self.build("foo")
            self.assertIsNotNone(
                skill_api._fact_slice_get_origin(a["slice_token"]))
            self.assertIsNone(
                skill_api._fact_slice_get_origin(b["slice_token"]))
            self.assertIsNotNone(
                skill_api._fact_slice_get_origin(c["slice_token"]))
        finally:
            skill_api._FACT_SLICE_REGISTRY_MAX = original

    def test_f28_error_semantics_are_specific_and_preserve_contract(self) -> None:
        built = self.build()
        cases = [
            (resolve_fact_slice(self.root, self.database, slice=built["slice"]),
             "invalid_request", "slice_token_required", False),
            (resolve_fact_slice(
                self.root, self.database, slice=built["slice"],
                slice_token="forged-token-value"),
             "invalid_request", "slice_token_unknown", False),
        ]
        tampered = copy.deepcopy(built["slice"])
        tampered["facts"].append({"fact_id": "tampered"})
        cases.append((
            resolve_fact_slice(
                self.root, self.database, slice=tampered,
                slice_token=built["slice_token"]),
            "invalid_request", "slice_content_mismatch", False))
        cases.append((
            resolve_fact_slice(
                Path(self.temp.name) / "other-case", self.database,
                slice=built["slice"], slice_token=built["slice_token"]),
            "invalid_request", "case_mismatch", False))
        copy_database = Path(self.temp.name) / "copy.db"
        shutil.copy2(self.database, copy_database)
        cases.append((
            resolve_fact_slice(
                self.root, copy_database,
                slice=built["slice"], slice_token=built["slice_token"]),
            "invalid_request", "database_mismatch", False))
        repo_id, generation = self.identity()
        with mock.patch.object(
                skill_api, "_fact_slice_repo_state",
                return_value=(repo_id + "-other", generation)):
            repo_result = resolve_fact_slice(
                self.root, self.database,
                slice=built["slice"], slice_token=built["slice_token"])
        cases.append((
            repo_result, "invalid_request", "repo_mismatch", False))
        cases.append((
            resolve_fact_slice(
                self.root, self.database, slice=built["slice"],
                slice_token=built["slice_token"], ir_version="1"),
            "unsupported_only", "ir_not_supported", True))
        origin_tampered = copy.deepcopy(built["slice"])
        origin_tampered["slice_id"] = "fs:other"
        cases.append((
            resolve_fact_slice(
                self.root, self.database, slice=origin_tampered,
                slice_token=built["slice_token"]),
            "invalid_request", "slice_origin_mismatch", False))
        for result, status, error, keeps_slice in cases:
            with self.subTest(error=error):
                self.assert_envelope(
                    result, status, error, keeps_slice=keeps_slice)
                self.assertTrue(result["reason"])
        with mock.patch(
                "provenlattice.fact_slice.build_fact_slice",
                side_effect=FactSliceError("invalid_selector", "")):
            empty_detail = resolve_fact_slice(
                self.root, self.database,
                selector={"kind": "symbol", "symbol": "foo"})
        self.assertEqual(empty_detail["status"], "invalid_request")
        self.assertEqual(empty_detail["error"], "invalid_selector")
        self.assertEqual(empty_detail["reason"], "invalid_selector")
        self.assertIsNone(empty_detail["slice"])
        stale = self.build()
        self.bump_generation()
        stale_result = resolve_fact_slice(
            self.root, self.database,
            slice=stale["slice"], slice_token=stale["slice_token"])
        self.assert_envelope(
            stale_result, "stale", "generation_changed", keeps_slice=True)
        self.assertEqual(stale_result["reason"], "generation_changed")


if __name__ == "__main__":
    unittest.main()
