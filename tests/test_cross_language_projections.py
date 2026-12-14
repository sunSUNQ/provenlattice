"""Regression guards for rejected cross-language CALLS across projections.

Issue #194 (A2): a CALLS relation rejected by the language/linkage gate must
not reappear as a caller/callee, call-semantics target, candidate, evidence
assertion, Fact Slice fact/relation, or Skill API slice fact.
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from provenlattice.evidence_projection import skill_api
from provenlattice.fact_slice import (
    FactSliceBudget,
    FactSliceRequest,
    build_fact_slice,
)
from provenlattice.graph import full_index
from provenlattice.query import GraphQuery


FILES = {
    "java/com/example/Case.java": """\
package com.example;

public class Case {
    void run() {
        helper();
        foreignOnly();
        new ForeignWidget();
        String value = javaFactory();
    }

    void helper() {
    }

    String javaFactory() {
        return "";
    }
}
""",
    "python/foreign.py": """\
def foreignOnly():
    return 1


def pythonCaller():
    return foreignOnly()
""",
    "cpp/widget.cpp": """\
struct ForeignWidget {
};

void unrelated() {
}
""",
    "cpp/bridge.cpp": """\
extern "C" int c_helper(int);

int cpp_entry(int x) {
    return c_helper(x);
}
""",
    "c/legacy.c": """\
int c_helper(int x) {
    return x + 1;
}
""",
    "c/use.c": """\
#include "gen/part.c.inc"

void use_translation_unit(void) {
    part();
}
""",
    "c/gen/part.c.inc": """\
static void part(void) {
}
""",
}

JAVA_RUN = "com.example.Case.run"
JAVA_HELPER = "com.example.Case.helper"
JAVA_FACTORY = "com.example.Case.javaFactory"
PY_FOREIGN = "python.foreign.foreignOnly"
PY_CALLER = "python.foreign.pythonCaller"
CPP_WIDGET = "ForeignWidget"
CPP_ENTRY = "cpp_entry"
C_TRANSLATION_UNIT = "use_translation_unit"


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def collect_strings(value) -> set[str]:
    found: set[str] = set()

    def visit(item) -> None:
        if isinstance(item, dict):
            for child in item.values():
                visit(child)
        elif isinstance(item, list):
            for child in item:
                visit(child)
        elif isinstance(item, str):
            found.add(item)

    visit(value)
    return found


class CrossLanguageProjectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "repo"
        for name, text in FILES.items():
            write(self.root / name, text)
        self.database = Path(self.temp.name) / "graph.db"
        full_index(self.root, self.database)
        with closing(sqlite3.connect(self.database)) as db:
            db.row_factory = sqlite3.Row
            self.nodes = {
                row["qualified_name"]: dict(row)
                for row in db.execute("SELECT * FROM nodes WHERE kind IN ('Function','Method','Struct','Class')")
            }
            self.raw_calls = {
                (row["path"], row["raw_name"], row["start_line"]): dict(row)
                for row in db.execute(
                    """SELECT rr.*, f.path
                       FROM raw_references rr
                       JOIN files f ON f.file_id = rr.file_id
                       WHERE rr.reference_type='CALLS'"""
                )
            }

    def node_id(self, qualified: str) -> str:
        matches = [row["id"] for q, row in self.nodes.items() if q == qualified or q.endswith("." + qualified)]
        self.assertTrue(matches, f"missing node {qualified}")
        return matches[0]

    def test_raw_references_keep_source_line_and_drop_rejected_target(self) -> None:
        java_file = "java/com/example/Case.java"
        foreign = self.raw_calls[(java_file, "foreignOnly", 6)]
        widget = self.raw_calls[(java_file, "ForeignWidget", 7)]
        for row in (foreign, widget):
            self.assertNotEqual(row["status"], "resolved")
            self.assertIsNone(row["resolved_symbol_id"])
            self.assertEqual(json.loads(row["candidate_symbols"]), [])
            self.assertEqual(json.loads(row["metadata"]).get("demote_reason"),
                             "language_incompatible")
        self.assertEqual(foreign["start_line"], 6)
        self.assertEqual(widget["start_line"], 7)
        controls = [self.raw_calls[(java_file, "helper", 5)],
                    self.raw_calls[(java_file, "javaFactory", 8)]]
        self.assertTrue(all(row["status"] == "resolved" for row in controls))

    def test_call_semantics_and_candidates_have_no_rejected_target(self) -> None:
        foreign_id = self.node_id(PY_FOREIGN)
        widget_id = self.node_id(CPP_WIDGET)
        with GraphQuery(self.database) as query:
            semantics = query.get_call_semantics(JAVA_RUN)["data"]
            by_callee = {site["callee"]: site for site in semantics["sites"]}
            self.assertEqual(by_callee["foreignOnly"]["class"], "unresolved")
            self.assertIsNone(by_callee["foreignOnly"]["target"])
            self.assertEqual(by_callee["foreignOnly"]["candidates"], [])
            self.assertEqual(by_callee["ForeignWidget"]["class"], "unresolved")
            self.assertIsNone(by_callee["ForeignWidget"]["target"])
            self.assertEqual(by_callee["ForeignWidget"]["candidates"], [])
            self.assertTrue(any(site["class"] == "direct" and site["target"] == "helper"
                                for site in semantics["sites"]))
            raw = query.get_raw_references(owner_symbol_id=self.node_id(JAVA_RUN))["data"]
            for row in raw:
                self.assertNotIn(row["resolved_symbol_id"], {foreign_id, widget_id})
                self.assertFalse({foreign_id, widget_id} & set(row["candidate_symbols"]))
            calls = [row for row in raw if row["reference_type"] == "CALLS"]
            self.assertEqual(min(row["start_line"] for row in calls if row["raw_name"] == "foreignOnly"), 6)
            summary = query.get_analysis_summary(JAVA_RUN)["data"]
            strings = collect_strings(summary)
            self.assertNotIn(foreign_id, strings)
            self.assertNotIn(widget_id, strings)

    def test_callers_and_callees_exclude_rejected_targets_and_keep_controls(self) -> None:
        with GraphQuery(self.database) as query:
            foreign_callers = {row["qualified_name"] for row in query.get_callers(PY_FOREIGN)["data"]}
            self.assertEqual(foreign_callers, {PY_CALLER})
            self.assertNotIn(JAVA_RUN, foreign_callers)
            widget_callers = query.get_callers(CPP_WIDGET)["data"]
            self.assertEqual(widget_callers, [])
            callees = {row["qualified_name"] for row in query.get_callees(JAVA_RUN)["data"]}
            self.assertEqual(callees, {JAVA_HELPER, JAVA_FACTORY})
            self.assertNotIn(PY_FOREIGN, callees)
            self.assertNotIn(CPP_WIDGET, callees)
            # Legal C/C++ translation-unit relation remains available.
            self.assertIn(C_TRANSLATION_UNIT, {
                row["qualified_name"] for row in query.get_callers("part")["data"]
            })

    def test_references_and_subgraph_do_not_expose_rejected_calls(self) -> None:
        run_id = self.node_id(JAVA_RUN)
        with GraphQuery(self.database) as query:
            refs = query.get_references(PY_FOREIGN)["data"]
            self.assertNotIn(JAVA_RUN, {row["qualified_name"] for row in refs})
            subgraph = query.get_subgraph(PY_FOREIGN, max_hops=1, max_nodes=100)["data"]
            self.assertNotIn(run_id, {node["id"] for node in subgraph["nodes"]})
            self.assertNotIn(JAVA_RUN, {node["qualified_name"] for node in subgraph["nodes"]})
            widget_sub = query.get_subgraph(CPP_WIDGET, max_hops=1, max_nodes=100)["data"]
            self.assertNotIn(run_id, {node["id"] for node in widget_sub["nodes"]})

    def test_evidence_bundle_and_subgraph_have_no_rejected_assertion(self) -> None:
        run_id = self.node_id(JAVA_RUN)
        foreign_id = self.node_id(PY_FOREIGN)
        widget_id = self.node_id(CPP_WIDGET)
        with GraphQuery(self.database) as query:
            for anchor in (JAVA_RUN, PY_FOREIGN, CPP_WIDGET):
                result = query.explain_symbol(anchor)
                strings = collect_strings(result)
                if anchor == JAVA_RUN:
                    self.assertNotIn(foreign_id, strings)
                    self.assertNotIn(widget_id, strings)
                else:
                    self.assertNotIn(run_id, strings)
            semantics = query.get_call_semantics(JAVA_RUN)["data"]
            self.assertFalse(any(site["target"] in (PY_FOREIGN, CPP_WIDGET)
                                 for site in semantics["sites"]))

    def test_fact_slice_and_skill_api_do_not_emit_rejected_calls(self) -> None:
        budget = FactSliceBudget(max_facts=200, max_relations=200, max_locations=200,
                                 max_payload_bytes=400000, max_candidates=50, max_files=20)
        run_id = self.node_id(JAVA_RUN)
        foreign_id = self.node_id(PY_FOREIGN)
        widget_id = self.node_id(CPP_WIDGET)
        requests = [
            {"kind": "symbol", "symbol": JAVA_RUN, "max_hops": 1},
            {"kind": "symbol", "symbol": PY_FOREIGN, "max_hops": 1},
            {"kind": "file", "path": "java/com/example/Case.java"},
            {"kind": "scope", "path": "java"},
        ]
        for selector in requests:
            first = build_fact_slice(
                self.root, self.database,
                request=FactSliceRequest("audit", selector, budget=budget))
            second = build_fact_slice(
                self.root, self.database,
                request=FactSliceRequest("audit", selector, budget=budget))
            self.assertEqual(first["facts"], second["facts"])
            self.assertEqual(first["relations"], second["relations"])
            strings = collect_strings(first)
            if selector.get("symbol") != PY_FOREIGN:
                self.assertNotIn(foreign_id, strings)
                self.assertNotIn(widget_id, strings)
            for relation in first["relations"]:
                self.assertFalse(
                    relation["src"] == run_id and relation["dst"] in {foreign_id, widget_id},
                    relation,
                )
            slice_value = skill_api.resolve_fact_slice(
                self.root, self.database, selector=selector, task_type="audit")
            self.assertEqual(slice_value["status"], "ok")
            slice_strings = collect_strings(slice_value)
            if selector.get("symbol") != PY_FOREIGN:
                self.assertNotIn(foreign_id, slice_strings)
                self.assertNotIn(widget_id, slice_strings)

    def test_skill_evidence_ir_contains_no_rejected_target(self) -> None:
        foreign_id = self.node_id(PY_FOREIGN)
        widget_id = self.node_id(CPP_WIDGET)
        result = skill_api.resolve_evidence(
            self.root, self.database, defect_type="race_condition")
        self.assertEqual(result["ir_schema_version"], "1")
        strings = collect_strings(result)
        self.assertNotIn(foreign_id, strings)
        self.assertNotIn(widget_id, strings)


if __name__ == "__main__":
    unittest.main()
