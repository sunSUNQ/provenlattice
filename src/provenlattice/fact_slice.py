"""Fact Slice V1: bounded, provenance-carrying selection over existing facts.

The slice is a read-only selection layer.  It calls the existing query
surfaces once per selector and never creates a second fact store, a second
evidence-projection chain, or a third IR.  Candidate Suggest consumes a slice;
this module never produces a verdict.
"""

from __future__ import annotations

import copy
import hashlib
import json
import time
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Mapping

from . import __version__
from .analysis_query import query_analysis
from .defect_query import query_defect_candidates
from .evidence_projection import adapter, ir, ir_v2, ir_v2_source
from .execution_query import query_execution
from .query import GraphQuery
from .storage import SQLiteStorage
from .trace_chain import assemble_trace_chain

TASK_TYPES = frozenset({"detection", "codegen", "explain", "audit"})
SELECTOR_KINDS = frozenset({"symbol", "file", "defect_candidate", "scope"})
FACT_KINDS = frozenset({"graph", "analysis", "defect", "evidence"})
NOT_RECORDED = "NOT_RECORDED"

_ENTRY_POINTS = {
    "race_condition": adapter.analyze_shared_access,
    "double_free": adapter.analyze_double_free,
    "lock_order": adapter.analyze_lock_order,
    "resource_lifetime": adapter.analyze_resource_lifetime,
    "use_after_free": adapter.analyze_use_after_free,
    "null_flow": adapter.analyze_null_flow,
    "mismatched_free": adapter.analyze_mismatched_free,
}


@dataclass(frozen=True, slots=True)
class FactSliceBudget:
    max_facts: int = 20
    max_relations: int = 12
    max_locations: int = 20
    max_payload_bytes: int = 16384
    max_candidates: int = 50
    max_files: int = 20


@dataclass(frozen=True, slots=True)
class FactSliceRequest:
    task_type: str
    selector: dict
    kinds: tuple[str, ...] = ("graph",)
    budget: FactSliceBudget | None = None
    run_context: dict | None = None
    include_execution: bool = False


class FactSliceError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


def _new_result() -> dict[str, Any]:
    return {
        "facts": [], "relations": [], "locations": [],
        "queried": [], "present": [], "absent": [], "not_queried": [],
        "unsupported": [], "stale": [], "limitations": [],
        "internal": {}, "candidate_ids": [], "queries": 0, "connections": 0,
    }


def _clean_path(value: Any) -> str:
    text = str(value or "").replace("\\", "/").strip()
    if not text:
        raise FactSliceError("invalid_selector", "path/symbol/file is empty")
    p = PurePosixPath(text)
    if p.is_absolute() or ".." in p.parts or ":" in text:
        raise FactSliceError("invalid_selector", f"path must be repo-relative: {text!r}")
    return p.as_posix()


def _validate_request(request: FactSliceRequest) -> FactSliceBudget:
    if not isinstance(request, FactSliceRequest):
        raise FactSliceError("invalid_request", "request must be FactSliceRequest")
    if not isinstance(request.include_execution, bool):
        raise FactSliceError("invalid_request", "include_execution must be a bool")
    if request.task_type not in TASK_TYPES:
        raise FactSliceError("invalid_request", f"unknown task_type: {request.task_type!r}")
    selector = request.selector if isinstance(request.selector, Mapping) else None
    if not selector:
        raise FactSliceError("invalid_selector", "selector is required")
    if "include_execution" in selector and not isinstance(
            selector.get("include_execution"), bool):
        raise FactSliceError("invalid_selector", "selector.include_execution must be a bool")
    kind = selector.get("kind")
    if kind not in SELECTOR_KINDS:
        raise FactSliceError("invalid_selector", f"unknown selector kind: {kind!r}")
    if kind == "symbol":
        if not isinstance(selector.get("symbol"), str) or not selector["symbol"].strip():
            raise FactSliceError("invalid_selector", "symbol selector needs a symbol")
        max_hops = selector.get("max_hops", 1)
        if not isinstance(max_hops, int) or max_hops < 0 or max_hops > 2:
            raise FactSliceError("invalid_selector", "max_hops must be 0..2")
    elif kind in ("file", "scope"):
        _clean_path(selector.get("path"))
        if kind == "scope" and "max_files" in selector:
            max_files = selector["max_files"]
            if not isinstance(max_files, int) or max_files < 1:
                raise FactSliceError("invalid_selector", "max_files must be >= 1")
    else:
        candidate_ids = selector.get("candidate_ids")
        if not isinstance(candidate_ids, list) or not candidate_ids:
            raise FactSliceError("invalid_selector", "candidate_ids must be a non-empty list")
        if any(not isinstance(value, str) or not value for value in candidate_ids):
            raise FactSliceError("invalid_selector", "candidate_ids must be non-empty strings")
        if len(candidate_ids) != len(set(candidate_ids)):
            raise FactSliceError("invalid_selector", "candidate_ids must be unique")
        if "defect_type" in selector and not isinstance(selector["defect_type"], str):
            raise FactSliceError("invalid_selector", "defect_type must be a string")
    kinds = request.kinds
    if not isinstance(kinds, tuple) or not kinds:
        raise FactSliceError("invalid_kind", "kinds must be a non-empty tuple")
    if any(kind not in FACT_KINDS for kind in kinds):
        raise FactSliceError("invalid_kind", f"unknown kind: {kinds!r}")
    if "defect" in kinds and "evidence" in kinds:
        raise FactSliceError(
            "invalid_kind_combination",
            "defect and evidence are mutually exclusive in PR-A")
    if "evidence" in kinds:
        if kind != "defect_candidate" or len(selector["candidate_ids"]) != 1:
            raise FactSliceError(
                "evidence_requires_single_candidate",
                "evidence kind requires exactly one defect_candidate")
        if not selector.get("defect_type"):
            raise FactSliceError(
                "invalid_selector", "evidence kind requires selector.defect_type")
    budget = request.budget or FactSliceBudget()
    if not isinstance(budget, FactSliceBudget):
        raise FactSliceError("invalid_budget", "budget must be FactSliceBudget")
    values = (budget.max_facts, budget.max_relations, budget.max_locations,
              budget.max_payload_bytes, budget.max_candidates, budget.max_files)
    if any(not isinstance(value, int) or value < 1 for value in values):
        raise FactSliceError("invalid_budget", "budget fields must be positive integers")
    if kind == "defect_candidate" and len(selector["candidate_ids"]) > budget.max_candidates:
        raise FactSliceError(
            "too_many_candidates",
            f"{len(selector['candidate_ids'])} > max_candidates={budget.max_candidates}")
    return budget


def _repo_context(repo, database) -> tuple[Path, Path, str, int]:
    root = Path(repo).resolve()
    db = Path(database).resolve() if database else root / ".provenlattice" / "codegraph.db"
    with SQLiteStorage(db) as storage:
        repository = storage.repository()
        if not repository:
            raise FactSliceError("base_graph_required", "run `provenlattice index` first")
        repo_id = repository["repo_id"]
        generation = storage.current_generation(repo_id)
    return root, db, repo_id, generation


def _read_generation(database: Path, repo_id: str) -> int:
    with SQLiteStorage(database) as storage:
        return storage.current_generation(repo_id)


def _read_json(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if not value:
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _source_provenance(source: str, query: str, generation: int, **extra: Any) -> dict:
    return {"source": source, "query": query, "generation": generation, **extra}


def _merge_limitations(*groups: Iterable[Any]) -> list[str]:
    out: list[str] = []
    for group in groups:
        for item in group or ():
            text = str(item)
            if text and text not in out:
                out.append(text)
    return out


def _fact(fact_id: Any, fact_type: str, *, source: str, file: str = "",
          line: int = 0, line_span: Iterable[int] | None = None,
          confidence: float | None = None, resolution_status: str = "resolved",
          provenance: dict | None = None, candidate_ids: Iterable[str] = (),
          primary_candidate_id: str | None = None,
          limitations: Iterable[str] = ()) -> dict:
    candidate_ids = [str(value) for value in candidate_ids if value]
    return {
        "fact_id": str(fact_id or ""),
        "fact_type": str(fact_type),
        "candidate_ids": candidate_ids,
        "primary_candidate_id": primary_candidate_id,
        "source": source,
        "file": str(file or ""),
        "line": int(line or 0),
        "line_span": [int(value or 0) for value in (line_span or (line, line))],
        "confidence": confidence,
        "resolution_status": resolution_status,
        "provenance": provenance or {},
        "limitations": [str(value) for value in limitations if value],
    }


def _relation(relation_id: Any, relation_type: str, src: Any, dst: Any, *,
              provenance: dict | None = None,
              limitations: Iterable[str] = ()) -> dict:
    return {
        "relation_id": str(relation_id or ""),
        "relation_type": str(relation_type),
        "src": str(src or ""),
        "dst": str(dst or ""),
        "provenance": provenance or {},
        "limitations": [str(value) for value in limitations if value],
    }


def _location(fact: Mapping[str, Any]) -> dict | None:
    if not fact.get("file") and not fact.get("line"):
        return None
    return {
        "file": fact.get("file") or "",
        "line": int(fact.get("line") or 0),
        "line_span": list(fact.get("line_span") or [0, 0]),
        "role": fact.get("fact_type") or "",
        "semantic_role": fact.get("fact_type") or "",
        "source_fact_id": fact.get("fact_id") or "",
    }


def _node_fact(node: Mapping[str, Any], *, source: str, generation: int,
               file_paths: Mapping[str, str], query: str) -> dict:
    metadata = _read_json(node.get("metadata"))
    file_path = str(metadata.get("relative_path") or file_paths.get(str(node.get("file_id") or ""), ""))
    line = int(node.get("start_line") or 0)
    end = int(node.get("end_line") or line)
    return _fact(
        node.get("id"), str(node.get("kind") or "symbol"), source=source,
        file=file_path, line=line, line_span=(line, end),
        confidence=1.0, resolution_status="resolved",
        provenance=_source_provenance(source, query, generation),
    )


def _storage_node_fact(row: Mapping[str, Any], *, source: str, generation: int,
                       file_paths: Mapping[str, str], query: str) -> dict:
    metadata = _read_json(row.get("metadata"))
    file_path = str(metadata.get("relative_path") or file_paths.get(str(row.get("file_id") or ""), ""))
    line = int(row.get("start_line") or 0)
    end = int(row.get("end_line") or line)
    return _fact(
        row.get("id"), str(row.get("kind") or "symbol"), source=source,
        file=file_path, line=line, line_span=(line, end),
        confidence=1.0, resolution_status="resolved",
        provenance=_source_provenance(source, query, generation),
    )


def _add_fact(result: dict, fact: dict, *, candidates: Iterable[str] = ()) -> None:
    ids = [str(value) for value in candidates if value]
    for candidate_id in ids:
        if candidate_id not in fact["candidate_ids"]:
            fact["candidate_ids"].append(candidate_id)
    result["facts"].append(fact)


def _add_relation(result: dict, relation: dict) -> None:
    if relation["src"] and relation["dst"]:
        result["relations"].append(relation)


def _execution_filter(database: Path, selector: Mapping[str, Any]) -> dict:
    override = selector.get("execution")
    override = override if isinstance(override, Mapping) else {}

    def pick(key: str, selector_key: str):
        if key in override and override.get(key) is not None:
            return override[key]
        return selector.get(selector_key)

    kind = selector.get("kind")
    file = pick("file", "execution_file")
    path_prefix = pick("path_prefix", "execution_prefix")
    line = pick("line", "execution_line")
    status = pick("status", "execution_status")
    site = pick("site", "execution_site")
    if kind == "file" and file is None:
        file = selector.get("path")
    elif kind == "scope" and file is None and path_prefix is None:
        path = _clean_path(selector["path"]).rstrip("/")
        if path and path != ".":
            path_prefix = path
    elif kind == "symbol" and file is None and path_prefix is None:
        try:
            with GraphQuery(database) as query:
                data = query.get_definition(str(selector["symbol"])).get("data")
                if isinstance(data, Mapping):
                    file = query._source_path(data)
        except Exception:  # noqa: BLE001 - filter resolution is best-effort
            file = None
    return {"file": file, "path_prefix": path_prefix, "line": line,
            "status": status, "site": site}


def _execution_fact(entry: Mapping[str, Any], envelope: Mapping[str, Any],
                    generation: int) -> dict:
    line = int(entry.get("line") or 0)
    status = str(entry.get("status") or "unresolved")
    limitations = []
    if status != "resolved":
        limitations.append(f"target_{status}")
    asset = envelope.get("asset") if isinstance(envelope.get("asset"), Mapping) else {}
    entry_evidence = entry.get("evidence") if isinstance(entry.get("evidence"), Mapping) else {}
    resolution_evidence = (
        entry_evidence.get("target_resolution")
        if isinstance(entry_evidence.get("target_resolution"), Mapping) else {})
    provenance = _source_provenance(
        "execution", "query_execution", generation,
        asset_digest=asset.get("asset_digest"),
        input_version=asset.get("input_version"),
        base_generation=asset.get("base_generation"),
        fact_id=entry.get("fact_id"),
        resolution_fact_id=resolution_evidence.get("fact_id"),
        exec_api=entry.get("exec_api"), status=status, reason=entry.get("reason"),
        interpreter=entry.get("interpreter"), command=entry.get("command"),
        script=resolution_evidence.get("script"),
        path_basis=resolution_evidence.get("path_basis"),
        cwd_verified=resolution_evidence.get("cwd_verified"),
        target=entry.get("target"), targets=entry.get("targets") or [],
        arguments=entry.get("arguments") or [],
        definition_sources=entry.get("definition_sources") or [],
    )
    return _fact(
        entry.get("fact_id"), "execution_call_site", source="execution",
        file=str(entry.get("file") or ""), line=line, line_span=(line, line),
        confidence=1.0 if status == "resolved" else None,
        resolution_status=status, provenance=provenance, limitations=limitations,
    )


def _collect_execution(database: Path, selector: Mapping[str, Any],
                       generation: int) -> dict:
    result = _new_result()
    filters = _execution_filter(database, selector)
    envelope = query_execution(database, enabled=True, **filters)
    result["queried"].append("execution_query")
    result["connections"] += 1
    result["queries"] += 1
    result["execution"] = envelope
    status = envelope.get("status")
    if status == "ready":
        result["present"].append("execution")
        if (envelope.get("counts") or {}).get("matched") == 0:
            result["absent"].append("execution_no_matches")
            result["limitations"].append("execution_no_matches")
        for entry in envelope.get("entries") or ():
            result["facts"].append(_execution_fact(entry, envelope, generation))
    elif status == "built_empty":
        result["present"].append("execution")
        result["limitations"].append("execution_built_empty")
    elif status == "stale":
        result["stale"].append("execution_stale")
        result["limitations"].append("execution_stale")
    elif status in ("not_built", "disabled"):
        result["not_queried"].append(f"execution_{status}")
        result["limitations"].append(f"execution_{status}")
    else:
        token = f"execution_{status}"
        result["unsupported"].append(token)
        result["limitations"].append(token)
    return result


def _collect_graph(repo: Path, database: Path, selector: Mapping[str, Any],
                   budget: FactSliceBudget, generation: int) -> dict:
    result = _new_result()
    kind = selector["kind"]
    if kind == "symbol":
        result["queried"].append("GraphQuery")
        result["queries"] += 5
        result["connections"] += 1
        with GraphQuery(database) as query:
            symbol = str(selector["symbol"])
            found = query.find_symbol(symbol)
            if not found.get("data"):
                result["absent"].append("symbol_not_found")
                result["limitations"].append("symbol_not_found")
                return result
            for node in found["data"]:
                _add_fact(result, _node_fact(node, source="graph", generation=generation,
                                             file_paths={}, query="GraphQuery.find_symbol"))
            definition = query.get_definition(symbol)
            if definition.get("data"):
                _add_fact(result, _node_fact(definition["data"], source="graph",
                                             generation=generation, file_paths={},
                                             query="GraphQuery.get_definition"))
            for name, method in (
                ("get_callers", query.get_callers),
                ("get_callees", query.get_callees),
                ("get_references", query.get_references),
            ):
                for node in method(symbol).get("data") or ():
                    _add_fact(result, _node_fact(node, source="graph", generation=generation,
                                                 file_paths={}, query=f"GraphQuery.{name}"))
            subgraph = query.get_subgraph(symbol, max_hops=int(selector.get("max_hops", 1)),
                                          max_nodes=budget.max_facts)
            sub_data = subgraph.get("data") or {}
            for node in sub_data.get("nodes") or ():
                _add_fact(result, _node_fact(node, source="graph", generation=generation,
                                             file_paths={}, query="GraphQuery.get_subgraph"))
            for edge in sub_data.get("edges") or ():
                _add_relation(result, _relation(
                    edge.get("id"), edge.get("type"), edge.get("src_id"), edge.get("dst_id"),
                    provenance=_source_provenance("graph", "GraphQuery.get_subgraph", generation)))
        result["present"].append("graph")
        return result

    paths: list[str]
    if kind == "file":
        paths = [_clean_path(selector["path"])]
    else:
        paths = []
        prefix = _clean_path(selector["path"]).rstrip("/")
        with SQLiteStorage(database) as storage:
            rows = storage.rows(
                "SELECT path FROM files WHERE path=? OR path LIKE ? ORDER BY path LIMIT ?",
                (prefix, f"{prefix}/%", min(int(selector.get("max_files", budget.max_files)),
                                           budget.max_files)),
            )
            paths = [row["path"] for row in rows]
        if not paths:
            result["absent"].append("scope_empty")
            return result
    result["queried"].append("SQLiteStorage.files")
    result["connections"] += 1
    with SQLiteStorage(database) as storage:
        file_rows = storage.rows("SELECT file_id, path FROM files")
        file_paths = {row["file_id"]: row["path"] for row in file_rows}
        for path in paths:
            row = storage.row("SELECT file_id, path FROM files WHERE path=?", (path,))
            if row is None:
                result["absent"].append(path)
                result["limitations"].append("file_not_found")
                continue
            file_id = row["file_id"]
            node_rows = storage.rows(
                "SELECT * FROM nodes WHERE file_id=? ORDER BY id LIMIT ?",
                (file_id, max(budget.max_facts * 4, 50)),
            )
            for node in node_rows:
                _add_fact(result, _storage_node_fact(
                    node, source="graph", generation=generation, file_paths=file_paths,
                    query="SQLiteStorage.nodes"))
            node_ids = [node["id"] for node in node_rows]
            if node_ids:
                placeholders = ",".join("?" for _ in node_ids)
                edge_rows = storage.rows(
                    f"SELECT * FROM edges WHERE src_id IN ({placeholders}) "
                    f"OR dst_id IN ({placeholders}) ORDER BY id LIMIT ?",
                    (*node_ids, *node_ids, budget.max_relations * 4),
                )
                for edge in edge_rows:
                    _add_relation(result, _relation(
                        edge.get("id"), edge.get("type"), edge.get("src_id"),
                        edge.get("dst_id"),
                        provenance=_source_provenance("graph", "SQLiteStorage.edges", generation)))
            ref_rows = storage.rows(
                "SELECT * FROM raw_references WHERE file_id=? ORDER BY id LIMIT ?",
                (file_id, budget.max_facts),
            )
            for ref in ref_rows:
                line = int(ref.get("start_line") or 0)
                _add_fact(result, _fact(
                    ref.get("id"), "reference", source="graph", file=path, line=line,
                    line_span=(line, int(ref.get("end_line") or line)),
                    confidence=ref.get("confidence"),
                    resolution_status=str(ref.get("status") or "unresolved"),
                    provenance=_source_provenance("graph", "SQLiteStorage.raw_references", generation),
                    limitations=("reference_%s" % ref.get("status"),) if ref.get("status") else (),
                ))
    result["present"].append("graph")
    return result


def _collect_analysis(repo: Path, database: Path, paths: Iterable[str],
                      budget: FactSliceBudget, generation: int) -> dict:
    result = _new_result()
    result["queried"].append("analysis_query")
    with SQLiteStorage(database) as storage:
        has_state = storage.row(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='analysis_state'")
        if has_state is None:
            result["not_queried"].append("analysis_not_built")
            result["limitations"].append("analysis_not_built")
            return result
        for path in paths:
            file_row = storage.row("SELECT file_id FROM files WHERE path=?", (path,))
            if file_row is None:
                continue
            features = sorted({
                row["feature"].split(":", 1)[0]
                for row in storage.rows(
                    "SELECT DISTINCT feature FROM analysis_state WHERE file_id=? ORDER BY feature",
                    (file_row["file_id"],))
            })
            for feature in features:
                result["queries"] += 1
                envelope = query_analysis(repo, feature, file_path=path, database=database)
                status = envelope.get("status")
                if status == "available":
                    result["present"].append(f"{feature}:{path}")
                    for node in envelope.get("nodes") or ():
                        payload = node.get("payload") or {}
                        line = int(payload.get("start_line") or 0)
                        _add_fact(result, _fact(
                            node.get("analysis_node_id"),
                            f"{feature}:{node.get('kind') or 'fact'}",
                            source="analysis", file=path, line=line,
                            line_span=(line, int(payload.get("end_line") or line)),
                            confidence=payload.get("confidence"),
                            resolution_status=str(payload.get("resolution_status") or "resolved"),
                            provenance=_source_provenance("analysis", "analysis_query", generation,
                                                          feature=feature),
                            limitations=payload.get("limitations") or (),
                        ))
                    for edge in envelope.get("edges") or ():
                        _add_relation(result, _relation(
                            edge.get("analysis_edge_id"), edge.get("kind"),
                            edge.get("src_id"), edge.get("dst_id"),
                            provenance=_source_provenance("analysis", "analysis_query", generation,
                                                          feature=feature)))
                else:
                    token = str(envelope.get("reason") or status or "analysis_unavailable")
                    result["stale" if status == "stale" else "unsupported"].append(token)
                    result["limitations"].append(token)
    if not result["present"] and not result["limitations"]:
        result["not_queried"].append("analysis_not_built")
        result["limitations"].append("analysis_not_built")
    return result


def _candidate_id(candidate: Mapping[str, Any]) -> str:
    value = candidate.get("evidence_id")
    if value:
        return str(value)
    return ":".join(str(candidate.get(key) or "") for key in
                    ("defect_key", "anchor", "discriminator"))


def _collect_defect(repo: Path, database: Path, selector: Mapping[str, Any],
                    budget: FactSliceBudget, generation: int) -> dict:
    result = _new_result()
    result["queried"].append("defect_query")
    result["queries"] += 1
    candidate_ids = [str(value) for value in selector["candidate_ids"]]
    result["candidate_ids"] = candidate_ids
    try:
        answer = query_defect_candidates(
            repo, defect_type=str(selector.get("defect_type") or "all"),
            database=database, max_candidates=max(budget.max_candidates, len(candidate_ids)),
        )
    except Exception as exc:  # noqa: BLE001 - fail closed through the slice error
        raise FactSliceError("failed", f"defect query failed: {type(exc).__name__}: {exc}") from exc
    status = answer.get("status")
    if status != "available":
        result["stale" if status == "stale" else "unsupported"].append(status or "defect_unavailable")
        result["limitations"].append(str(answer.get("reason") or status or "defect_unavailable"))
        return result
    by_id = {_candidate_id(candidate): candidate for candidate in answer.get("candidates") or ()}
    result["present"].append("defect")
    for candidate_id in candidate_ids:
        candidate = by_id.get(candidate_id)
        if candidate is None:
            result["absent"].append(candidate_id)
            result["limitations"].append("candidate_not_found")
            continue
        anchor = _candidate_anchor(candidate)
        _add_fact(result, _fact(
            candidate_id, "defect_candidate", source="defect",
            file=anchor.get("file") or "", line=anchor.get("line") or 0,
            line_span=anchor.get("line_span") or (anchor.get("line") or 0,
                                                   anchor.get("line") or 0),
            confidence=candidate.get("confidence"),
            resolution_status=str(candidate.get("resolution_status") or "unresolved"),
            provenance=_source_provenance("defect", "query_defect_candidates", generation),
            candidate_ids=(candidate_id,), primary_candidate_id=candidate_id,
            limitations=candidate.get("missing_evidence") or (),
        ))
        for raw in candidate.get("facts") or ():
            fact = _candidate_fact(raw, candidate_id, generation)
            if fact:
                _add_fact(result, fact)
        for raw in candidate.get("uncertain_facts") or ():
            fact = _candidate_fact(raw, candidate_id, generation,
                                   resolution_status="uncertain",
                                   extra_limitations=("uncertain_fact",))
            if fact:
                _add_fact(result, fact)
        try:
            trace = assemble_trace_chain(candidate, candidate_id)
        except Exception:  # noqa: BLE001 - trace is optional evidence, never a query failure
            trace = []
        if trace:
            result["internal"].setdefault("traces", {})[candidate_id] = trace
    return result


def _candidate_anchor(candidate: Mapping[str, Any]) -> dict:
    subject = candidate.get("subject") or {}
    metadata = candidate.get("metadata") or {}
    span = metadata.get("anchor_span") or {}
    file = span.get("relative_path") or metadata.get("relative_path") or subject.get("file") or ""
    line = int(span.get("start_line") or subject.get("start_line") or 0)
    end = int(span.get("end_line") or subject.get("end_line") or line)
    return {"file": file, "line": line, "line_span": [line, end]}


def _candidate_fact(raw: Mapping[str, Any], candidate_id: str, generation: int, *,
                    resolution_status: str | None = None,
                    extra_limitations: Iterable[str] = ()) -> dict | None:
    if not isinstance(raw, Mapping):
        return None
    fact_id = raw.get("fact_id") or raw.get("event_id") or raw.get("source_fact_id") or ""
    fact_type = raw.get("fact_type") or raw.get("type") or raw.get("event_type") or "fact"
    file = raw.get("file") or raw.get("relative_path") or ""
    line = int(raw.get("line") or raw.get("start_line") or 0)
    end = int(raw.get("end_line") or line)
    limitations = list(raw.get("limitations") or ())
    limitations.extend(extra_limitations)
    return _fact(
        fact_id, str(fact_type), source="defect", file=str(file), line=line,
        line_span=(line, end), confidence=raw.get("confidence"),
        resolution_status=str(resolution_status or raw.get("resolution_status") or "resolved"),
        provenance=_source_provenance("defect", "query_defect_candidates", generation),
        candidate_ids=(candidate_id,), primary_candidate_id=None,
        limitations=limitations,
    )


def _collect_evidence(repo: Path, database: Path, selector: Mapping[str, Any],
                      generation: int) -> dict:
    result = _new_result()
    result["candidate_ids"] = [str(value) for value in selector["candidate_ids"]]
    kind = selector["kind"]
    if kind == "defect_candidate":
        defect_type = str(selector["defect_type"])
        entry = _ENTRY_POINTS.get(defect_type)
        if entry is None:
            raise FactSliceError("unsupported", f"no evidence entry for {defect_type!r}")
        result["queried"].append("EvidenceProjection")
        result["queries"] += 1
        bundle = entry(repo, database)
        result["internal"]["factbundle"] = bundle
        candidate_id = result["candidate_ids"][0]
        status = str(bundle.get("status") or "failed")
        _add_fact(result, _fact(
            candidate_id, "defect_candidate", source="evidence",
            confidence=None, resolution_status=status,
            provenance=_source_provenance("evidence", "EvidenceProjection", generation),
            candidate_ids=(candidate_id,), primary_candidate_id=candidate_id,
            limitations=(str(bundle.get("reason") or ""),) if bundle.get("reason") else (),
        ))
        if status in ("ok", "partial"):
            result["present"].append("evidence")
        elif status == "empty":
            result["absent"].append("evidence_empty")
            result["limitations"].append("evidence_empty")
        else:
            result["unsupported"].append(status)
            result["limitations"].append(str(bundle.get("reason") or status))
        return result
    if kind == "file":
        result["queried"].append("IRV2Source")
        result["queries"] += 1
        record = ir_v2_source.assemble_ir_v2_input(
            repo, database, file_path=_clean_path(selector["path"]),
            defect_type=str(selector.get("defect_type") or "race_condition"))
        result["internal"]["ir_v2_input"] = record
        status = str(record.get("status") or "failed")
        _add_fact(result, _fact(
            f"file:{selector['path']}", "file", source="evidence",
            file=_clean_path(selector["path"]), resolution_status=status,
            provenance=_source_provenance("evidence", "assemble_ir_v2_input", generation),
            limitations=(record.get("reason"),) if record.get("reason") else (),
        ))
        if status == "available":
            result["present"].append("evidence")
        else:
            result["unsupported"].append(status)
            result["limitations"].append(str(record.get("reason") or status))
        return result
    raise FactSliceError("ir_not_supported", "evidence supports candidate or file selectors only")


def _fact_key(fact: Mapping[str, Any]) -> tuple:
    if fact.get("fact_id"):
        return ("id", fact.get("fact_type"), fact.get("fact_id"))
    return ("pos", fact.get("fact_type"), fact.get("source"), fact.get("file"),
            fact.get("line"), fact.get("candidate_ids"))


def _dedupe_facts(facts: Iterable[dict]) -> list[dict]:
    selected: dict[tuple, dict] = {}
    for fact in facts:
        key = _fact_key(fact)
        current = selected.get(key)
        if current is None:
            selected[key] = fact
            continue
        for candidate_id in fact.get("candidate_ids") or ():
            if candidate_id not in current["candidate_ids"]:
                current["candidate_ids"].append(candidate_id)
        current["limitations"] = _merge_limitations(current["limitations"], fact.get("limitations"))
    return list(selected.values())


def _dedupe_locations(locations: Iterable[dict]) -> list[dict]:
    selected: dict[tuple, dict] = {}
    for location in locations:
        key = (location.get("file"), location.get("line"), tuple(location.get("line_span") or ()),
               location.get("semantic_role"), location.get("source_fact_id"))
        selected.setdefault(key, location)
    return list(selected.values())


def _fact_priority(fact: Mapping[str, Any]) -> tuple:
    if fact.get("primary_candidate_id") and fact.get("fact_type") == "defect_candidate":
        rank = 0
    elif fact.get("candidate_ids"):
        rank = 1
    elif fact.get("source") == "execution":
        rank = 1
    elif fact.get("source") == "graph":
        rank = 2
    else:
        rank = 3
    resolution = {"resolved": 0, "ambiguous": 1, "unresolved": 2,
                  "uncertain": 3}.get(str(fact.get("resolution_status") or ""), 4)
    try:
        confidence = float(fact.get("confidence") or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0
    return (rank, -confidence, resolution,
            str(fact.get("fact_type") or ""), str(fact.get("fact_id") or ""))


def _payload_bytes(facts, relations, locations) -> int:
    return len(json.dumps({"facts": facts, "relations": relations, "locations": locations},
                          ensure_ascii=False, sort_keys=True).encode("utf-8"))


def _apply_budget(facts: list[dict], relations: list[dict], locations: list[dict],
                  budget: FactSliceBudget, candidate_ids: list[str]) -> tuple:
    facts = sorted(_dedupe_facts(facts), key=_fact_priority)
    anchors = {cid: False for cid in candidate_ids}
    kept: list[dict] = []
    omitted_facts = 0
    for fact in facts:
        if len(kept) >= budget.max_facts:
            omitted_facts += 1
            continue
        kept.append(fact)
        for cid in fact.get("candidate_ids") or ():
            if cid in anchors and (fact.get("primary_candidate_id") == cid
                                   or fact.get("fact_type") == "defect_candidate"):
                anchors[cid] = True
    kept_fact_ids = {fact.get("fact_id") for fact in kept}
    available_fact_ids = {fact.get("fact_id") for fact in facts}
    kept_relations: list[dict] = []
    omitted_relations = 0
    for relation in relations:
        endpoints = (relation.get("src"), relation.get("dst"))
        if endpoints[0] not in available_fact_ids or endpoints[1] not in available_fact_ids:
            # Outside the selector's fact scope: not a budget truncation.
            continue
        if len(kept_relations) >= budget.max_relations:
            omitted_relations += 1
            continue
        if endpoints[0] not in kept_fact_ids or endpoints[1] not in kept_fact_ids:
            omitted_relations += 1
            continue
        kept_relations.append(relation)
    locations = _dedupe_locations(locations)
    kept_locations = locations[:budget.max_locations]
    omitted_locations = max(0, len(locations) - len(kept_locations))
    payload = _payload_bytes(kept, kept_relations, kept_locations)
    while payload > budget.max_payload_bytes and len(kept) > len(candidate_ids):
        removed = kept.pop()
        for cid in removed.get("candidate_ids") or ():
            if anchors.get(cid) and not any(
                    cid in fact.get("candidate_ids") for fact in kept):
                anchors[cid] = False
        omitted_facts += 1
        payload = _payload_bytes(kept, kept_relations, kept_locations)
    while payload > budget.max_payload_bytes and kept_relations:
        kept_relations.pop()
        omitted_relations += 1
        payload = _payload_bytes(kept, kept_relations, kept_locations)
    while payload > budget.max_payload_bytes and len(kept_locations) > 1:
        kept_locations.pop()
        omitted_locations += 1
        payload = _payload_bytes(kept, kept_relations, kept_locations)
    truncation = {
        "truncated": bool(omitted_facts or omitted_relations or omitted_locations),
        "omitted_facts": omitted_facts,
        "omitted_relations": omitted_relations,
        "omitted_locations": omitted_locations,
        "omitted_bytes": max(0, payload - budget.max_payload_bytes),
        "critical_path_truncated": any(not value for value in anchors.values()),
        "reasons": [],
    }
    if omitted_facts:
        truncation["reasons"].append("max_facts")
    if omitted_relations:
        truncation["reasons"].append("max_relations")
    if omitted_locations:
        truncation["reasons"].append("max_locations")
    if payload > budget.max_payload_bytes:
        truncation["reasons"].append("max_payload_bytes")
    return kept, kept_relations, kept_locations, truncation, payload


def _candidate_coverage(candidate_ids: list[str], facts: Iterable[dict],
                        truncation: Mapping[str, Any],
                        before_counts: Mapping[str, int] | None = None) -> dict:
    coverage: dict[str, dict] = {}
    before_counts = before_counts or {}
    for candidate_id in candidate_ids:
        related = [fact for fact in facts if candidate_id in (fact.get("candidate_ids") or ())]
        anchor = [fact for fact in related
                  if fact.get("primary_candidate_id") == candidate_id
                  or fact.get("fact_type") == "defect_candidate"]
        if not related:
            status = "omitted"
            critical = True
        elif not anchor:
            status = "truncated"
            critical = True
        else:
            status = "ok"
            critical = False
        coverage[candidate_id] = {
            "status": status,
            "retained_facts": len(related),
            "omitted_facts": max(0, int(before_counts.get(candidate_id, 0)) - len(related)),
            "critical_path_truncated": critical,
        }
    if truncation.get("critical_path_truncated"):
        for item in coverage.values():
            if item["status"] == "ok" and not item["retained_facts"]:
                item["critical_path_truncated"] = True
    return coverage


def _build_slice_id(selector, kinds, budget, generation,
                    include_execution: bool = False) -> str:
    seed_value = {
        "selector": selector, "kinds": list(kinds),
        "budget": asdict(budget), "generation": generation,
    }
    if include_execution:
        seed_value["include_execution"] = True
    seed = json.dumps(seed_value, sort_keys=True, ensure_ascii=False)
    return "fs:" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]


def _coverage(parts: Iterable[dict], truncation: Mapping[str, Any], generation_changed: bool) -> dict:
    queried, present, absent, not_queried, unsupported, stale = [], [], [], [], [], []
    limitations: list[str] = []
    for part in parts:
        queried.extend(part.get("queried") or ())
        present.extend(part.get("present") or ())
        absent.extend(part.get("absent") or ())
        not_queried.extend(part.get("not_queried") or ())
        unsupported.extend(part.get("unsupported") or ())
        stale.extend(part.get("stale") or ())
        limitations.extend(part.get("limitations") or ())
    status = "ok"
    if generation_changed:
        status = "stale"
    elif unsupported:
        status = "unsupported_only" if not present else "partial"
    elif stale:
        status = "stale" if not present else "partial"
    elif truncation.get("truncated"):
        status = "partial"
    elif absent and present:
        status = "partial"
    elif not present:
        status = "empty"
    return {
        "status": status,
        "queried": sorted(set(queried)),
        "present": sorted(set(present)),
        "absent": sorted(set(absent)),
        "not_queried": sorted(set(not_queried)),
        "unsupported": sorted(set(unsupported)),
        "stale": sorted(set(stale)),
        "truncated": bool(truncation.get("truncated")),
    }, _merge_limitations(limitations)


def build_fact_slice(repo, database=None, *, request: FactSliceRequest) -> dict:
    """Build one bounded Fact Slice.  Read-only; no storage is created."""
    started = time.perf_counter()
    budget = _validate_request(request)
    root, db, repo_id, generation = _repo_context(repo, database)
    selector = dict(request.selector)
    kind = selector["kind"]
    include_execution = (
        request.include_execution or selector.get("include_execution") is True)
    parts: list[dict] = []
    if "graph" in request.kinds:
        parts.append(_collect_graph(root, db, selector, budget, generation))
    analysis_paths: list[str] = []
    if "analysis" in request.kinds:
        if kind == "file":
            analysis_paths = [_clean_path(selector["path"])]
        elif kind == "scope":
            prefix = _clean_path(selector["path"]).rstrip("/")
            with SQLiteStorage(db) as storage:
                analysis_paths = [row["path"] for row in storage.rows(
                    "SELECT path FROM files WHERE path=? OR path LIKE ? ORDER BY path LIMIT ?",
                    (prefix, f"{prefix}/%", budget.max_files))]
        elif kind == "symbol":
            with GraphQuery(db) as query:
                definition = query.get_definition(str(selector["symbol"])).get("data") or {}
                file_path = ((definition.get("metadata") or {}).get("relative_path")
                             if isinstance(definition.get("metadata"), dict) else None)
                if file_path:
                    analysis_paths = [file_path]
        if not analysis_paths:
            parts.append({"queried": [], "present": [], "absent": ["analysis_selector_unsupported"],
                          "not_queried": ["analysis_not_built"], "unsupported": [], "stale": [],
                          "limitations": ["analysis_not_built"]})
        else:
            parts.append(_collect_analysis(root, db, analysis_paths, budget, generation))
    if "defect" in request.kinds:
        parts.append(_collect_defect(root, db, selector, budget, generation))
    if "evidence" in request.kinds:
        parts.append(_collect_evidence(root, db, selector, generation))
    if include_execution:
        parts.append(_collect_execution(db, selector, generation))

    facts = []
    relations = []
    locations = []
    internal: dict[str, Any] = {}
    candidate_ids: list[str] = []
    execution_section = None
    for part in parts:
        facts.extend(part.get("facts") or ())
        relations.extend(part.get("relations") or ())
        for fact in part.get("facts") or ():
            location = _location(fact)
            if location:
                locations.append(location)
        internal.update(part.get("internal") or {})
        if "execution" in part:
            execution_section = part.get("execution")
        for candidate_id in part.get("candidate_ids") or ():
            if candidate_id not in candidate_ids:
                candidate_ids.append(candidate_id)
    facts = _dedupe_facts(facts)
    before_counts: dict[str, int] = {}
    for fact in facts:
        for candidate_id in fact.get("candidate_ids") or ():
            before_counts[candidate_id] = before_counts.get(candidate_id, 0) + 1
    facts, relations, locations, truncation, payload_bytes = _apply_budget(
        facts, relations, locations, budget, candidate_ids)
    coverage, limitations = _coverage(parts, truncation, False)
    if not candidate_ids and kind == "defect_candidate":
        candidate_ids = [str(value) for value in selector["candidate_ids"]]
    candidate_coverage = _candidate_coverage(candidate_ids, facts, truncation, before_counts)
    end_generation = _read_generation(db, repo_id)
    generation_changed = end_generation != generation
    if generation_changed:
        coverage, extra_limitations = _coverage(parts, truncation, True)
        limitations = _merge_limitations(limitations, extra_limitations,
                                          ["generation_changed_during_build"])
    if truncation.get("critical_path_truncated"):
        limitations = _merge_limitations(limitations, ["critical_path_truncated"])
    if truncation.get("truncated"):
        limitations = _merge_limitations(limitations, ["budget_exhausted"])
    elapsed_ms = (time.perf_counter() - started) * 1000
    serialization_started = time.perf_counter()
    slice_value = {
        "slice_id": _build_slice_id(
            selector, request.kinds, budget, generation,
            include_execution=include_execution),
        "run": {
            "code_revision": str((request.run_context or {}).get("code_revision") or NOT_RECORDED),
            "engine_version": str((request.run_context or {}).get("engine_version") or __version__),
            "db_snapshot_identity": f"{repo_id}:{generation}",
            "generation": generation,
        },
        "selector": selector,
        "facts": facts,
        "relations": relations,
        "locations": locations,
        "provenance": [
            {"source": "fact_slice", "query": "build_fact_slice",
             "generation": generation, "repo_id": repo_id},
        ],
        "coverage": coverage,
        "limitations": limitations,
        "truncation": truncation,
        "budget_usage": {
            "facts": len(facts),
            "relations": len(relations),
            "locations": len(locations),
            "payload_bytes": payload_bytes,
            "queries": sum(int(part.get("queries") or 0) for part in parts),
            "db_connections": 2 + sum(int(part.get("connections") or 0) for part in parts),
            "build_ms": round(elapsed_ms, 3),
            "serialization_ms": 0.0,
        },
        "candidate_coverage": candidate_coverage,
        "_internal": internal,
    }
    if include_execution:
        slice_value["execution"] = execution_section
    serialization_ms = (time.perf_counter() - serialization_started) * 1000
    slice_value["budget_usage"]["serialization_ms"] = round(serialization_ms, 3)
    return slice_value


def _run_context(slice_value: Mapping[str, Any], run_context: Mapping[str, Any] | None) -> dict:
    context = dict(run_context or {})
    run = slice_value.get("run") or {}
    for key in ("code_revision", "engine_version", "db_snapshot_identity"):
        context.setdefault(key, run.get(key))
    return context


def slice_to_ir_v1(slice_value: Mapping[str, Any], *, run_context: Mapping[str, Any] | None = None) -> dict:
    """Map a single-candidate evidence slice to the frozen Evidence IR V1."""
    internal = slice_value.get("_internal") or {}
    bundle = internal.get("factbundle")
    execution = slice_value.get("execution")
    execution = execution if isinstance(execution, Mapping) else None
    if execution is not None and not isinstance(bundle, Mapping):
        from .evidence_projection.execution_ir import execution_to_ir_v1

        evidence = execution_to_ir_v1(
            execution, run_context=_run_context(slice_value, run_context))
        problems = ir.validate_evidence_ir_v1(evidence)
        if problems:
            raise FactSliceError("ir_validation_failed", "; ".join(problems))
        return evidence
    if not isinstance(bundle, Mapping):
        raise FactSliceError("ir_not_supported",
                             "IR V1 mapping requires a single-candidate FactBundle v2.1")
    evidence = ir.factbundle_v2_1_to_ir(bundle, run_context=_run_context(slice_value, run_context))
    if execution is not None:
        evidence = dict(evidence)
        evidence["execution"] = copy.deepcopy(dict(execution))
    problems = ir.validate_evidence_ir_v1(evidence)
    if problems:
        raise FactSliceError("ir_validation_failed", "; ".join(problems))
    return evidence


def slice_to_ir_v2(slice_value: Mapping[str, Any], *, run_context: Mapping[str, Any] | None = None) -> dict:
    """Map a file-level concurrency slice to the existing IR V2."""
    internal = slice_value.get("_internal") or {}
    record = internal.get("ir_v2_input")
    execution = slice_value.get("execution")
    execution = execution if isinstance(execution, Mapping) else None
    if execution is not None and not isinstance(record, Mapping):
        from .evidence_projection.execution_ir import execution_to_ir_v2

        evidence = execution_to_ir_v2(
            execution, run_context=_run_context(slice_value, run_context))
        problems = ir_v2.validate_evidence_ir_v2(evidence)
        if problems:
            raise FactSliceError("ir_validation_failed", "; ".join(problems))
        return evidence
    if not isinstance(record, Mapping):
        raise FactSliceError("ir_not_supported",
                             "IR V2 mapping requires an assemble_ir_v2_input record")
    evidence = ir_v2.assemble_ir_v2(record, run_context=_run_context(slice_value, run_context))
    if execution is not None:
        evidence = dict(evidence)
        evidence["execution"] = copy.deepcopy(dict(execution))
    problems = ir_v2.validate_evidence_ir_v2(evidence)
    if problems:
        raise FactSliceError("ir_validation_failed", "; ".join(problems))
    return evidence


__all__ = [
    "FACT_KINDS",
    "SELECTOR_KINDS",
    "TASK_TYPES",
    "FactSliceBudget",
    "FactSliceError",
    "FactSliceRequest",
    "build_fact_slice",
    "slice_to_ir_v1",
    "slice_to_ir_v2",
]
