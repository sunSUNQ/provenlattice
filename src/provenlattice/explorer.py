"""Read-only Graph Explorer (S3 #191).

A bounded, parameterized operation layer over the existing GraphQuery. The
Explorer never accepts SQL and never writes: every operation validates its
arguments, resolves one anchor, and returns a deterministic page plus explicit
pagination/truncation metadata. Callers integrate S1 decl/def groups and S2
test markers through GraphQuery when those contracts are present; this module
adds no parallel graph semantics.
"""

from __future__ import annotations

import inspect
import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterable, Mapping

from .graph import StaleGraphError
from .query import CROSS_RELATIONS, SYMBOL_KINDS, GraphQuery

EXPLORER_VERSION = "explorer-v1"
OPERATIONS = (
    "describe", "find_symbol", "neighbors", "callers", "callees",
    "references", "impact", "subgraph", "evidence", "count", "summary",
)
DEFAULT_LIMIT = 50
MAX_LIMIT = 200
DEFAULT_DEPTH = 1
MAX_DEPTH = 3
DEFAULT_MAX_NODES = 100
MAX_NODES_CAP = 1000
DEFAULT_MAX_EDGES = 200
MAX_EDGES_CAP = 2000
DEFAULT_MAX_HOPS = 2
MAX_HOPS_CAP = 5
NODE_KINDS = tuple(sorted({
    *SYMBOL_KINDS, "File", "Directory", "Repository", "Document",
    "DocumentSection", "Requirement", "Spec", "ShardDocument", "Shard",
}))
EDGE_TYPES = tuple(sorted({
    "CALLS", "REFERENCES", "DEFINES", "CONTAINS", "IMPORTS", "IMPLEMENTS",
    "DEPENDS_ON", "BELONGS_TO", *CROSS_RELATIONS,
}))
TEST_ROLES = ("production", "test_file", "test", "mock", "spy", "fixture",
              "unknown")
ALLOWED_PARAMS: dict[str, frozenset[str]] = {
    "describe": frozenset(),
    "find_symbol": frozenset({"name", "qualified_name", "kind", "limit", "cursor"}),
    "neighbors": frozenset({
        "anchor", "direction", "edge_types", "depth", "max_nodes", "max_edges",
        "limit", "cursor", "include_test"}),
    "callers": frozenset({
        "anchor", "depth", "limit", "cursor", "include_test",
        "include_ambiguous"}),
    "callees": frozenset({"anchor", "depth", "limit", "cursor", "include_test"}),
    "references": frozenset({"anchor", "limit", "cursor", "include_ambiguous"}),
    "impact": frozenset({
        "anchor", "edge_types", "depth", "max_nodes", "max_edges", "limit",
        "cursor", "include_test"}),
    "subgraph": frozenset({"anchor", "max_hops", "max_nodes"}),
    "evidence": frozenset({
        "anchor", "max_evidence", "max_symbols", "max_edges", "max_sections",
        "analysis"}),
    "count": frozenset({"node_kind", "edge_type", "is_test"}),
    "summary": frozenset({"by"}),
}


class ExplorerError(Exception):
    """A structured fail-closed Explorer error."""

    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code
        self.detail = detail

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "detail": self.detail}


def _bounded(
    value: Any, name: str, *, default: int, minimum: int, maximum: int,
) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ExplorerError("invalid_parameter", f"{name} must be an integer")
    if value < minimum or value > maximum:
        raise ExplorerError(
            "invalid_parameter", f"{name} must be between {minimum} and {maximum}")
    return value


def _choice(value: Any, name: str, choices: Iterable[str], default: str) -> str:
    if value is None:
        return default
    text = str(value)
    allowed = tuple(choices)
    if text not in allowed:
        raise ExplorerError(
            "invalid_parameter",
            f"{name} must be one of: {', '.join(allowed)}")
    return text


def _edge_types(value: Any) -> tuple[str, ...] | None:
    if value is None:
        return None
    if isinstance(value, str):
        parts = [part.strip() for part in value.split(",") if part.strip()]
    elif isinstance(value, (list, tuple)):
        parts = [str(part).strip() for part in value if str(part).strip()]
    else:
        raise ExplorerError("invalid_parameter", "edge_types must be a list or CSV")
    unknown = sorted(set(parts) - set(EDGE_TYPES))
    if unknown:
        raise ExplorerError(
            "invalid_parameter", f"unknown edge_types: {', '.join(unknown)}")
    return tuple(sorted(set(parts)))


def _paginate(items: list, *, limit: int, cursor: int) -> dict:
    total = len(items)
    page = items[cursor:cursor + limit]
    next_cursor = cursor + len(page)
    return {
        "total": total,
        "returned": len(page),
        "cursor": cursor,
        "next_cursor": next_cursor if next_cursor < total else None,
        "truncated": next_cursor < total,
        "limit": limit,
    }


def _encoded_metadata(row: Mapping[str, Any]) -> dict:
    """A row's metadata mapping, decoded from JSON text when needed.

    Storage rows (`view.all`) carry `metadata` as JSON text while decoded
    rows carry a mapping; both must read the same, otherwise every raw row
    looks unmarked (#212). Undecodable text fails closed to `{}`.
    """
    metadata = row.get("metadata") or {}
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except (TypeError, ValueError):
            return {}
    return metadata if isinstance(metadata, dict) else {}


def _is_test(row: Mapping[str, Any]) -> bool:
    return bool(_encoded_metadata(row).get("is_test"))


def _candidate_ids(row: Mapping[str, Any]) -> set[str]:
    candidates = row.get("candidate_symbols") or []
    if isinstance(candidates, str):
        try:
            candidates = json.loads(candidates)
        except (TypeError, ValueError):
            return set()
    return {str(candidate) for candidate in candidates if candidate}


def _sort_nodes(rows: Iterable[Mapping[str, Any]]) -> list[dict]:
    decoded = [dict(row) for row in rows]
    return sorted(
        decoded,
        key=lambda row: (str(row.get("qualified_name") or ""),
                         str(row.get("id") or "")),
    )


def _sort_edges(rows: Iterable[Mapping[str, Any]]) -> list[dict]:
    decoded = [dict(row) for row in rows]
    return sorted(
        decoded,
        key=lambda row: (str(row.get("src_id") or ""),
                         str(row.get("dst_id") or ""),
                         str(row.get("type") or ""),
                         str(row.get("id") or "")),
    )


class GraphExplorer:
    def __init__(self, repo: str | Path, database: str | Path | None = None):
        self.repo = Path(repo).resolve()
        self.database = (Path(database).resolve() if database
                         else self.repo / ".provenlattice" / "codegraph.db")

    def _query(self) -> GraphQuery:
        if not self.database.exists():
            raise ExplorerError(
                "not_built", f"graph database not found: {self.database}")
        try:
            return GraphQuery(self.database)
        except StaleGraphError as error:
            raise ExplorerError("stale", str(error)) from error
        except sqlite3.DatabaseError as error:
            raise ExplorerError("corrupt", str(error)) from error

    def _anchor(self, query: GraphQuery, anchor: str) -> dict:
        if not anchor:
            raise ExplorerError("invalid_parameter", "anchor is required")
        result = query.get_definition(anchor)
        data = result.get("data")
        if data:
            return data
        symbols = query.find_symbol(anchor).get("data") or []
        if not symbols:
            raise ExplorerError("unknown_symbol", f"no symbol matches {anchor!r}")
        if len(symbols) > 1:
            raise ExplorerError(
                "anchor_ambiguous",
                f"{len(symbols)} symbols match {anchor!r}; pass a symbol id")
        return symbols[0]

    @staticmethod
    def _callers_with_tests(
        query: GraphQuery, anchor: str, *, include_ambiguous: bool,
        include_test: bool,
    ) -> dict:
        parameters = inspect.signature(query.get_callers).parameters
        kwargs: dict[str, Any] = {"include_ambiguous": include_ambiguous}
        if "include_test" in parameters:
            kwargs["include_test"] = include_test
        result = query.get_callers(anchor, **kwargs)
        if "include_test" not in parameters and not include_test:
            data = [item for item in result.get("data") or []
                    if not _is_test(item)]
            kept = {item["id"] for item in data}
            result["data"] = data
            result["evidence"] = [
                item for item in result.get("evidence") or []
                if item.get("source_id") in kept]
            result["possible_callers"] = [
                item for item in result.get("possible_callers") or []
                if not item.get("caller_is_test")]
        return result

    def describe(self) -> dict:
        return {
            "read_only": True,
            "operations": list(OPERATIONS),
            "node_kinds": list(NODE_KINDS),
            "edge_types": list(EDGE_TYPES),
            "test_roles": list(TEST_ROLES),
            "schema": {
                "nodes": ["id", "kind", "name", "qualified_name", "file_id",
                          "language", "signature", "start_line", "end_line",
                          "metadata"],
                "edges": ["id", "src_id", "dst_id", "type", "provenance",
                          "confidence", "metadata"],
                "raw_references": ["id", "owner_symbol_id", "raw_name",
                                   "reference_type", "status",
                                   "resolved_symbol_id", "candidate_symbols"],
            },
            "limits": {
                "limit": {"default": DEFAULT_LIMIT, "max": MAX_LIMIT},
                "depth": {"default": DEFAULT_DEPTH, "max": MAX_DEPTH},
                "max_nodes": {"default": DEFAULT_MAX_NODES, "max": MAX_NODES_CAP},
                "max_edges": {"default": DEFAULT_MAX_EDGES, "max": MAX_EDGES_CAP},
                "max_hops": {"default": DEFAULT_MAX_HOPS, "max": MAX_HOPS_CAP},
            },
            "sql": "not accepted; use the structured operations",
        }

    def find_symbol(self, params: Mapping[str, Any]) -> dict:
        name = params.get("name") or params.get("qualified_name")
        if not name:
            raise ExplorerError("invalid_parameter", "name is required")
        kind = params.get("kind")
        if kind is not None:
            kind = _choice(kind, "kind", NODE_KINDS, "")
        limit = _bounded(params.get("limit"), "limit",
                         default=DEFAULT_LIMIT, minimum=1, maximum=MAX_LIMIT)
        cursor = _bounded(params.get("cursor"), "cursor",
                          default=0, minimum=0, maximum=1_000_000)
        with self._query() as query:
            result = query.find_symbol(str(name))
            nodes = result.get("data") or []
            if kind:
                nodes = [node for node in nodes if node.get("kind") == kind]
            nodes = _sort_nodes(nodes)
            return {"nodes": nodes[cursor:cursor + limit],
                    "pagination": _paginate(nodes, limit=limit, cursor=cursor)}

    def _neighbors(
        self, params: Mapping[str, Any], *, default_types: tuple[str, ...] | None,
        default_direction: str,
    ) -> dict:
        anchor = str(params.get("anchor") or "")
        direction = _choice(params.get("direction"), "direction",
                            ("in", "out", "both"), default_direction)
        types = _edge_types(params.get("edge_types")) or default_types
        depth = _bounded(params.get("depth"), "depth",
                         default=DEFAULT_DEPTH, minimum=0, maximum=MAX_DEPTH)
        max_nodes = _bounded(params.get("max_nodes"), "max_nodes",
                             default=DEFAULT_MAX_NODES, minimum=1,
                             maximum=MAX_NODES_CAP)
        max_edges = _bounded(params.get("max_edges"), "max_edges",
                             default=DEFAULT_MAX_EDGES, minimum=1,
                             maximum=MAX_EDGES_CAP)
        limit = _bounded(params.get("limit"), "limit",
                         default=DEFAULT_LIMIT, minimum=1, maximum=MAX_LIMIT)
        cursor = _bounded(params.get("cursor"), "cursor",
                          default=0, minimum=0, maximum=1_000_000)
        include_test = bool(params.get("include_test", False))
        with self._query() as query:
            root = self._anchor(query, anchor)
            seen = {str(root["id"])}
            frontier = {str(root["id"])}
            selected: dict[str, dict] = {}
            truncated = False
            for _level in range(depth):
                if not frontier:
                    break
                if len(seen) >= max_nodes:
                    truncated = True
                    break
                values = tuple(sorted(frontier))
                placeholders = ",".join("?" for _ in values)
                rows = query.view.query(
                    "Edge",
                    f"SELECT * FROM edges WHERE src_id IN ({placeholders}) "
                    f"OR dst_id IN ({placeholders})",
                    (*values, *values),
                    lambda row: (row.get("src_id") in frontier
                                 or row.get("dst_id") in frontier),
                )
                next_frontier: set[str] = set()
                for edge in sorted(rows, key=lambda row: str(row.get("id"))):
                    if types is not None and edge.get("type") not in types:
                        continue
                    if direction == "out" and edge.get("src_id") not in frontier:
                        continue
                    if direction == "in" and edge.get("dst_id") not in frontier:
                        continue
                    other = (edge.get("dst_id")
                             if edge.get("src_id") in frontier
                             else edge.get("src_id"))
                    if direction == "in" and edge.get("dst_id") in frontier:
                        other = edge.get("src_id")
                    if len(selected) >= max_edges:
                        truncated = True
                        break
                    if other not in seen and len(seen) >= max_nodes:
                        truncated = True
                        continue
                    if other not in seen:
                        seen.add(str(other))
                        next_frontier.add(str(other))
                    selected[str(edge["id"])] = edge
                frontier = next_frontier
            nodes = _sort_nodes(query.view.by_ids("Node", seen))
            if not include_test:
                nodes = [node for node in nodes
                         if str(node.get("id")) == str(root["id"])
                         or not _is_test(node)]
                visible = {str(node["id"]) for node in nodes}
                selected = {edge_id: edge for edge_id, edge in selected.items()
                            if str(edge.get("src_id")) in visible
                            and str(edge.get("dst_id")) in visible}
            edges = _sort_edges(selected.values())
            page = nodes[cursor:cursor + limit]
            page_ids = {str(node["id"]) for node in page}
            page_edges = [edge for edge in edges
                          if str(edge.get("src_id")) in page_ids
                          and str(edge.get("dst_id")) in page_ids]
            return {
                "anchor": root,
                "nodes": page,
                "edges": page_edges,
                "pagination": _paginate(nodes, limit=limit, cursor=cursor),
                "truncated": truncated,
            }

    def neighbors(self, params: Mapping[str, Any]) -> dict:
        return self._neighbors(params, default_types=None, default_direction="both")

    def callers(self, params: Mapping[str, Any]) -> dict:
        anchor = str(params.get("anchor") or "")
        depth = _bounded(params.get("depth"), "depth",
                         default=DEFAULT_DEPTH, minimum=1, maximum=MAX_DEPTH)
        include_test = bool(params.get("include_test", False))
        include_ambiguous = bool(params.get("include_ambiguous", False))
        if depth == 1:
            with self._query() as query:
                root = self._anchor(query, anchor)
                result = self._callers_with_tests(
                    query, anchor, include_ambiguous=include_ambiguous,
                    include_test=include_test)
                data = _sort_nodes(result.get("data") or [])
                limit = _bounded(params.get("limit"), "limit",
                                 default=DEFAULT_LIMIT, minimum=1,
                                 maximum=MAX_LIMIT)
                cursor = _bounded(params.get("cursor"), "cursor",
                                  default=0, minimum=0, maximum=1_000_000)
                return {
                    "anchor": root,
                    "callers": data[cursor:cursor + limit],
                    "possible_callers": (result.get("possible_callers") or [])
                    if include_ambiguous else [],
                    "pagination": _paginate(data, limit=limit, cursor=cursor),
                }
        return self._neighbors(
            {**params, "edge_types": ["CALLS"], "direction": "in"},
            default_types=("CALLS",), default_direction="in")

    def callees(self, params: Mapping[str, Any]) -> dict:
        anchor = str(params.get("anchor") or "")
        depth = _bounded(params.get("depth"), "depth",
                         default=DEFAULT_DEPTH, minimum=1, maximum=MAX_DEPTH)
        include_test = bool(params.get("include_test", False))
        if depth == 1:
            with self._query() as query:
                root = self._anchor(query, anchor)
                result = query.get_callees(anchor)
                data = _sort_nodes(result.get("data") or [])
                if not include_test:
                    data = [item for item in data if not _is_test(item)]
                limit = _bounded(params.get("limit"), "limit",
                                 default=DEFAULT_LIMIT, minimum=1,
                                 maximum=MAX_LIMIT)
                cursor = _bounded(params.get("cursor"), "cursor",
                                  default=0, minimum=0, maximum=1_000_000)
                return {
                    "anchor": root,
                    "callees": data[cursor:cursor + limit],
                    "pagination": _paginate(data, limit=limit, cursor=cursor),
                }
        return self._neighbors(
            {**params, "edge_types": ["CALLS"], "direction": "out"},
            default_types=("CALLS",), default_direction="out")

    def references(self, params: Mapping[str, Any]) -> dict:
        anchor = str(params.get("anchor") or "")
        include_ambiguous = bool(params.get("include_ambiguous", False))
        limit = _bounded(params.get("limit"), "limit",
                         default=DEFAULT_LIMIT, minimum=1, maximum=MAX_LIMIT)
        cursor = _bounded(params.get("cursor"), "cursor",
                          default=0, minimum=0, maximum=1_000_000)
        with self._query() as query:
            root = self._anchor(query, anchor)
            result = query.get_references(anchor)
            data = _sort_nodes(result.get("data") or [])
            possible = (self._possible_references(query, str(root["id"]))
                        if include_ambiguous else [])
            return {
                "anchor": root,
                "references": data[cursor:cursor + limit],
                "possible_references": possible[cursor:cursor + limit],
                "pagination": _paginate(data, limit=limit, cursor=cursor),
                "include_ambiguous": include_ambiguous,
            }

    @staticmethod
    def _possible_references(query: GraphQuery, target_id: str) -> list[dict]:
        rows = query.view.query(
            "RawReference",
            "SELECT * FROM raw_references WHERE status='ambiguous'",
            (),
            lambda row: target_id in _candidate_ids(row),
        )
        items = []
        for row in rows:
            candidates = _candidate_ids(row)
            if target_id not in candidates:
                continue
            owners = query.view.by_ids("Node", [row.get("owner_symbol_id")])
            owner = owners[0] if owners else {}
            items.append({
                "raw_reference_id": row.get("id"),
                "owner_symbol_id": row.get("owner_symbol_id"),
                "owner_qualified_name": owner.get("qualified_name", ""),
                "reference_type": row.get("reference_type"),
                "raw_name": row.get("raw_name"),
                "status": row.get("status"),
                "candidate_symbols": sorted(candidates),
                "source_file": row.get("file_id"),
                "source_line": row.get("start_line"),
            })
        items.sort(key=lambda item: (str(item["source_file"]),
                                      item["source_line"] or 0,
                                      str(item["raw_reference_id"])))
        return items

    def impact(self, params: Mapping[str, Any]) -> dict:
        types = _edge_types(params.get("edge_types"))
        return self._neighbors(
            {**params,
             "edge_types": list(types) if types else ["CALLS", "REFERENCES"],
             "direction": "in"},
            default_types=("CALLS", "REFERENCES"), default_direction="in")

    def subgraph(self, params: Mapping[str, Any]) -> dict:
        anchor = str(params.get("anchor") or "")
        max_hops = _bounded(params.get("max_hops"), "max_hops",
                            default=DEFAULT_MAX_HOPS, minimum=0,
                            maximum=MAX_HOPS_CAP)
        max_nodes = _bounded(params.get("max_nodes"), "max_nodes",
                             default=DEFAULT_MAX_NODES, minimum=1,
                             maximum=MAX_NODES_CAP)
        with self._query() as query:
            result = query.get_subgraph(anchor, max_hops, max_nodes)
            data = result.get("data") or {}
            nodes = _sort_nodes(data.get("nodes") or [])
            return {
                "nodes": nodes,
                "edges": _sort_edges(data.get("edges") or []),
                "max_hops": max_hops,
                "max_nodes": max_nodes,
                "truncated": bool(data.get("truncated") or len(nodes) >= max_nodes),
            }

    def evidence(self, params: Mapping[str, Any]) -> dict:
        anchor = str(params.get("anchor") or "")
        max_evidence = _bounded(params.get("max_evidence"), "max_evidence",
                                default=20, minimum=1, maximum=MAX_LIMIT)
        max_symbols = _bounded(params.get("max_symbols"), "max_symbols",
                               default=8, minimum=0, maximum=MAX_LIMIT)
        max_edges = _bounded(params.get("max_edges"), "max_edges",
                             default=12, minimum=0, maximum=MAX_EDGES_CAP)
        max_sections = _bounded(params.get("max_sections"), "max_sections",
                                default=6, minimum=0, maximum=MAX_LIMIT)
        with self._query() as query:
            return query.explain_symbol(
                anchor, max_evidence=max_evidence, max_symbols=max_symbols,
                max_edges=max_edges, max_sections=max_sections,
                analysis=params.get("analysis"))

    def count(self, params: Mapping[str, Any]) -> dict:
        node_kind = params.get("node_kind")
        if node_kind is not None:
            node_kind = _choice(node_kind, "node_kind", NODE_KINDS, "")
        edge_type = params.get("edge_type")
        if edge_type is not None:
            edge_type = _choice(edge_type, "edge_type", EDGE_TYPES, "")
        is_test = params.get("is_test")
        if is_test is not None and not isinstance(is_test, bool):
            raise ExplorerError("invalid_parameter", "is_test must be a boolean")
        # #217: no parameter may be silently dropped. `node_kind` and
        # `is_test` both describe nodes and combine; `edge_type` counts a
        # different object and an edge carries no test marker, so the
        # combinations that cannot be answered are rejected.
        if edge_type and is_test is not None:
            raise ExplorerError(
                "invalid_parameter",
                "edge_type cannot be combined with is_test: an edge carries "
                "no test marker")
        if node_kind and edge_type:
            raise ExplorerError(
                "invalid_parameter",
                "node_kind and edge_type are mutually exclusive")
        with self._query() as query:
            counts: dict[str, int] = {}
            if node_kind or is_test is not None:
                if node_kind:
                    rows = query.view.query(
                        "Node", "SELECT * FROM nodes WHERE kind=?",
                        (node_kind,),
                        lambda row: row.get("kind") == node_kind)
                else:
                    rows = query.view.all("Node")
                if is_test is not None:
                    rows = [row for row in rows if _is_test(row) is is_test]
                counts["nodes"] = len(rows)
            elif edge_type:
                counts["edges"] = len([
                    row for row in query.view.query(
                        "Edge", "SELECT * FROM edges WHERE type=?",
                        (edge_type,),
                        lambda row: row.get("type") == edge_type)])
            else:
                counts["nodes"] = len(query.view.all("Node"))
                counts["edges"] = len(query.view.all("Edge"))
            return counts

    def summary(self, params: Mapping[str, Any]) -> dict:
        by = _choice(params.get("by"), "by",
                     ("kind", "edge_type", "language", "is_test"), "kind")
        with self._query() as query:
            if by == "edge_type":
                rows = query.view.all("Edge")
                key = lambda row: str(row.get("type") or "")
            else:
                rows = query.view.all("Node")
                if by == "language":
                    key = lambda row: str(row.get("language") or "")
                elif by == "is_test":
                    key = lambda row: "test" if _is_test(row) else "production"
                else:
                    key = lambda row: str(row.get("kind") or "")
            counts: dict[str, int] = {}
            for row in rows:
                name = key(row)
                counts[name] = counts.get(name, 0) + 1
            return {"by": by,
                    "counts": dict(sorted(counts.items()))}

    def run(self, operation: str, params: Mapping[str, Any] | None = None) -> dict:
        started = time.perf_counter()
        if operation not in OPERATIONS:
            raise ExplorerError(
                "unknown_operation",
                f"unknown operation {operation!r}; known: {', '.join(OPERATIONS)}")
        params = dict(params or {})
        unknown = sorted(set(params) - ALLOWED_PARAMS[operation])
        if unknown:
            raise ExplorerError(
                "invalid_parameter",
                f"unknown parameter(s) for {operation}: {', '.join(unknown)}")
        handlers = {
            "describe": lambda _params: self.describe(),
            "find_symbol": self.find_symbol,
            "neighbors": self.neighbors,
            "callers": self.callers,
            "callees": self.callees,
            "references": self.references,
            "impact": self.impact,
            "subgraph": self.subgraph,
            "evidence": self.evidence,
            "count": self.count,
            "summary": self.summary,
        }
        try:
            payload = handlers[operation](params)
        except ExplorerError:
            raise
        except (ValueError, TypeError) as error:
            raise ExplorerError("invalid_parameter", str(error)) from error
        except sqlite3.DatabaseError as error:
            raise ExplorerError("corrupt", str(error)) from error
        return {
            "version": EXPLORER_VERSION,
            "operation": operation,
            "status": "available",
            "query_time_ms": (time.perf_counter() - started) * 1000,
            "data": payload,
        }



def explore(
    repo: str | Path, operation: str, *, database: str | Path | None = None,
    **params: Any,
) -> dict:
    explorer = GraphExplorer(repo, database)
    try:
        return explorer.run(operation, params)
    except ExplorerError as error:
        return {
            "version": EXPLORER_VERSION,
            "operation": operation,
            "status": "failed",
            "error": error.to_dict(),
        }
