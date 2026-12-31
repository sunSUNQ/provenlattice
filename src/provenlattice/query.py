from __future__ import annotations

import hashlib
import json
import subprocess
import time
import unicodedata
from pathlib import Path

from .analysis_query import ANALYSIS_RESPONSE_NODE_LIMIT, query_analysis
from .context_budget import DEFAULT_CONTEXT_BUDGET, assemble_context
from .evidence import Evidence, EvidenceBundle, QueryBudget, evidence_id, rank_evidence
from .graph import StaleGraphError, graph_freshness
from .orchestrator import AnalysisRequestError as _AnalysisRequestError
from .overlay import GraphView
from .resolver import logical_function_group
from .retrieval import ALL_MODES, CANDIDATE_CAP, hybrid_retrieve
from .storage import decode_row
from .text_index import TextIndex


SYMBOL_KINDS = ("Namespace", "Class", "Struct", "Interface", "Function", "Method", "Type")
CROSS_RELATIONS = {"DESCRIBES", "CONSTRAINS", "IMPLEMENTED_BY", "VERIFIED_BY",
                   "BELONGS_TO", "DOCUMENTS"}

RAW_REFERENCE_MATCH_MODES = ("exact", "prefix", "substring")

COMPOSITE_SCHEMA = "pl-02-composite-query-v1"
COMPOSITE_QUERY_TYPES = ("symbol", "task")
COMPOSITE_INTENTS = ("locate", "context", "relations")


def _candidate_symbol_ids(row: dict) -> set[str]:
    """The candidate symbol ids a raw reference records, decoded."""
    candidates = row.get("candidate_symbols") or []
    if isinstance(candidates, str):
        try:
            candidates = json.loads(candidates)
        except (TypeError, ValueError):
            return set()
    return {str(candidate) for candidate in candidates if candidate}


def _row_metadata(row: dict) -> dict:
    """A row's metadata mapping, decoded from JSON text when needed."""
    metadata = row.get("metadata") or {}
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except ValueError:
            metadata = {}
    return metadata if isinstance(metadata, dict) else {}


def _row_is_test(row: dict) -> bool:
    return bool(_row_metadata(row).get("is_test"))


def _validate_context_budget(value) -> int:
    """Same fail-fast rule as the PL-03 budget contract (bytes, int, >= 0)."""
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError("budget_bytes must be an int")
    if value < 0:
        raise ValueError("budget_bytes must be >= 0")
    return value


_AMBIGUITY_SOURCE_KEYS = ("source", "sources", "entry_source",
                          "query_source", "origin", "term", "term_id")


def _ambiguity_text(value) -> str:
    if value is None:
        return ""
    return unicodedata.normalize("NFC", str(value)).strip()


def _ambiguity_path(value) -> str:
    return _ambiguity_text(value).replace("\\", "/")


def _ambiguity_line_key(value):
    if value is None:
        return None
    if isinstance(value, bool):
        return _ambiguity_text(value)
    if isinstance(value, int):
        return value
    text = _ambiguity_text(value)
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return text


def _ambiguity_line_sort(value) -> tuple:
    if value is None:
        return (2, 0, "")
    if isinstance(value, int) and not isinstance(value, bool):
        return (0, value, "")
    return (1, 0, str(value))


def _ambiguity_identity(candidate: dict, group: dict | None = None) -> tuple:
    """Unique identity computed from PL-04 ambiguity fields and task input."""
    group = group if isinstance(group, dict) else {}
    candidate = candidate if isinstance(candidate, dict) else {}
    symbol_id = _ambiguity_text(candidate.get("symbol_id") or group.get("symbol_id"))
    if symbol_id:
        return ("symbol_id", symbol_id)
    qualified_name = _ambiguity_text(
        candidate.get("qualified_name") or group.get("qualified_name"))
    name = _ambiguity_text(candidate.get("name") or group.get("name"))
    kind = _ambiguity_text(candidate.get("kind") or group.get("kind"))
    file_path = _ambiguity_path(candidate.get("file") or group.get("file"))
    start_line = _ambiguity_line_key(
        candidate.get("start_line") if candidate.get("start_line") is not None
        else group.get("start_line"))
    end_line = _ambiguity_line_key(
        candidate.get("end_line") if candidate.get("end_line") is not None
        else group.get("end_line"))
    return ("location", qualified_name or name, kind, file_path,
            start_line, end_line)


def _add_source_labels(value, labels: set[str]) -> None:
    if isinstance(value, dict):
        found = False
        for key in ("source", "origin", "term", "term_id", "query_source"):
            label = _ambiguity_text(value.get(key))
            if label:
                labels.add(label)
                found = True
        if not found:
            label = _ambiguity_text(value.get("name"))
            if label:
                labels.add(label)
                return
            for item in value.values():
                _add_source_labels(item, labels)
        return
    if isinstance(value, (list, tuple, set)):
        for item in value:
            _add_source_labels(item, labels)
        return
    label = _ambiguity_text(value)
    if label:
        labels.add(label)


def _collect_ambiguity_sources(container, labels: set[str]) -> None:
    if not isinstance(container, dict):
        return
    for key in _AMBIGUITY_SOURCE_KEYS:
        if key in container:
            _add_source_labels(container[key], labels)


def _ambiguity_field(entry: dict, field: str, priority: int, value) -> None:
    if value is None:
        return
    if field in ("start_line", "end_line"):
        normalized = _ambiguity_line_key(value)
    elif field == "file":
        normalized = _ambiguity_path(value)
    else:
        normalized = _ambiguity_text(value)
    if normalized in (None, ""):
        return
    entry["fields"].setdefault(field, []).append((priority, normalized))


def _pick_ambiguity_field(entry: dict, field: str):
    values = entry["fields"].get(field) or []
    if not values:
        return None
    best_priority = min(priority for priority, _ in values)
    picked = [value for priority, value in values if priority == best_priority]
    if field in ("start_line", "end_line"):
        return min(picked, key=_ambiguity_line_sort)
    return min(picked, key=str)


def _ambiguity_record_sort_key(record: dict) -> tuple:
    return (
        _ambiguity_text(record.get("qualified_name")),
        _ambiguity_text(record.get("symbol_id")),
        _ambiguity_text(record.get("kind")),
        _ambiguity_text(record.get("file")),
        _ambiguity_line_sort(record.get("start_line")),
        _ambiguity_line_sort(record.get("end_line")),
        _ambiguity_text(record.get("name")),
    )


def _merge_task_ambiguity(ambiguity, candidates) -> tuple[list[dict], list[str]]:
    """Deterministically merge duplicate task ambiguity identities."""
    merged: dict[tuple, dict] = {}
    group_names: set[str] = set()
    for group in ambiguity or []:
        if not isinstance(group, dict):
            continue
        group_name = _ambiguity_text(group.get("name"))
        if group_name:
            group_names.add(group_name)
        group_sources: set[str] = set()
        _collect_ambiguity_sources(group, group_sources)
        raw_candidates = group.get("candidates") or []
        if not isinstance(raw_candidates, (list, tuple)):
            continue
        for candidate in raw_candidates:
            if not isinstance(candidate, dict):
                continue
            identity = _ambiguity_identity(candidate, group)
            entry = merged.get(identity)
            if entry is None:
                entry = {"identity": identity, "names": set(), "sources": set(),
                         "fields": {}}
                merged[identity] = entry
            if group_name:
                entry["names"].add(group_name)
            candidate_name = _ambiguity_text(candidate.get("name"))
            if candidate_name:
                entry["names"].add(candidate_name)
            entry["sources"].update(group_sources)
            candidate_sources: set[str] = set()
            _collect_ambiguity_sources(candidate, candidate_sources)
            entry["sources"].update(candidate_sources)
            for field in ("symbol_id", "kind", "qualified_name", "file"):
                _ambiguity_field(entry, field, 0, candidate.get(field))
                _ambiguity_field(entry, field, 1, group.get(field))
            for field in ("start_line", "end_line"):
                _ambiguity_field(entry, field, 0, candidate.get(field))
                _ambiguity_field(entry, field, 1, group.get(field))

    candidate_sources: dict[tuple, set[str]] = {}
    if isinstance(candidates, (list, tuple)):
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            labels: set[str] = set()
            _collect_ambiguity_sources(candidate, labels)
            if labels:
                candidate_sources.setdefault(
                    _ambiguity_identity(candidate), set()).update(labels)

    records: list[dict] = []
    for entry in merged.values():
        names = sorted(entry["names"])
        labels = set(entry["sources"])
        labels.add("retrieval")
        labels.update(candidate_sources.get(entry["identity"], ()))
        records.append({
            "symbol_id": _pick_ambiguity_field(entry, "symbol_id"),
            "name": names[0] if names else None,
            "kind": _pick_ambiguity_field(entry, "kind"),
            "qualified_name": _pick_ambiguity_field(entry, "qualified_name"),
            "source": "retrieval",
            "status": "ambiguous",
            "file": _pick_ambiguity_field(entry, "file"),
            "start_line": _pick_ambiguity_field(entry, "start_line"),
            "end_line": _pick_ambiguity_field(entry, "end_line"),
            "names": names,
            "sources": sorted(labels),
        })
    records.sort(key=_ambiguity_record_sort_key)
    all_names = set(group_names)
    for record in records:
        all_names.update(record["names"])
    return records, sorted(all_names)


def _raw_name_clause(match: str, value: str) -> tuple[str, tuple]:
    """Case-sensitive SQL clause for the three name-match modes.

    ``instr`` is deliberately used instead of ``LIKE``: SQLite's default LIKE
    is case-insensitive for ASCII, and ``%`` / ``_`` / ``\\`` would need
    escaping. ``instr`` treats those characters literally and matches the
    in-memory overlay predicate exactly.
    """
    if match == "exact":
        return "raw_name = ?", (value,)
    if match == "prefix":
        return "instr(raw_name, ?) = 1", (value,)
    if match == "substring":
        return "instr(raw_name, ?) > 0", (value,)
    raise ValueError(
        f"unsupported raw-name match mode: {match!r}; "
        f"expected one of {RAW_REFERENCE_MATCH_MODES}"
    )


def _raw_name_matches(row: dict, match: str, value: str) -> bool:
    name = str(row.get("raw_name") or "")
    if match == "exact":
        return name == value
    if match == "prefix":
        return name.startswith(value)
    if match == "substring":
        return value in name
    raise ValueError(f"unsupported raw-name match mode: {match!r}")


def _bounded_payload_bytes(data: list, evidence: list) -> int:
    return len(json.dumps(
        {"data": data, "evidence": [item.to_dict() for item in evidence]},
        ensure_ascii=False, separators=(",", ":"),
    ))


def _parse_analysis_request(analysis):
    if analysis is None:
        return None
    if isinstance(analysis, str):
        names = [item.strip() for item in analysis.split(",") if item.strip()]
    else:
        names = [str(item).strip() for item in analysis if str(item).strip()]
    names = [name for name in names if name != "none"]
    if not names:
        return None
    unique: list[str] = []
    for name in names:
        if name not in unique:
            unique.append(name)
    return unique


def _count_tree(node) -> int:
    return 1 + sum(_count_tree(child) for child in node.get("children", []))


def _prune_tree(node, limit: int) -> tuple[dict, int]:
    kept = 1
    emitted = dict(node)
    children = []
    for child in node.get("children", []):
        if kept >= limit:
            break
        pruned, child_kept = _prune_tree(child, limit - kept)
        children.append(pruned)
        kept += child_kept
    emitted["children"] = children
    return emitted, kept


class GraphQuery:
    def __init__(
        self, database: str | Path, *, branch_overlay: str | Path | None = None,
        session_overlay: str | Path | None = None, current_base_commit: str | None = None,
        allow_stale: bool = False,
    ) -> None:
        self.view = GraphView(
            database, branch_overlay, session_overlay,
            current_base_commit=current_base_commit,
            allow_stale=allow_stale,
        )
        self.storage = self.view.base
        self.freshness = graph_freshness(self.storage)
        if not self.freshness["fresh"] and not allow_stale:
            self.view.close()
            raise StaleGraphError(self.freshness)
        self._evidence_context: tuple[str, str] | None = None

    def close(self) -> None:
        self.view.close()

    def __enter__(self) -> "GraphQuery":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    @property
    def graph_generation(self) -> int:
        return self.view.graph_generation

    def _result(self, data: object, started: float, evidence: list[Evidence] | None = None,
                *, query_type: str = "query", anchor: str = "") -> dict:
        evidence = rank_evidence(evidence or [])
        query_seed = json.dumps([query_type, anchor, self.graph_generation], separators=(",", ":"))
        return {"graph_generation": self.graph_generation,
                "query_time_ms": (time.perf_counter() - started) * 1000, "data": data,
                "query_id": f"Q-{hashlib.sha256(query_seed.encode()).hexdigest()[:20]}",
                "query_type": query_type, "anchor": anchor,
                "evidence": [item.to_dict() for item in evidence],
                "returned_evidence_ids": [item.evidence_id for item in evidence],
                "returned_evidence_count": len(evidence),
                "bundle_size": len(json.dumps([item.to_dict() for item in evidence],
                                               ensure_ascii=False))}

    def _context(self) -> tuple[str, str]:
        if self._evidence_context is not None:
            return self._evidence_context
        repository = decode_row(self.storage.repository()) if self.storage.repository() else {}
        repository_id = str(repository.get("repo_id") or repository.get("name") or "unknown")
        metadata = repository.get("metadata") or {}
        commit = str(metadata.get("commit") or "")
        if not commit and repository.get("root_path"):
            try:
                root_path = str(repository["root_path"])
                completed = subprocess.run(
                    ["git", "-c", f"safe.directory={root_path}", "-C", root_path,
                     "rev-parse", "HEAD"],
                    capture_output=True, text=True, timeout=5,
                )
                if completed.returncode == 0:
                    commit = completed.stdout.strip()
            except (OSError, subprocess.SubprocessError):
                pass
        self._evidence_context = (repository_id, commit or "unknown")
        return self._evidence_context

    def _source_path(self, node: dict | None) -> str | None:
        if not node:
            return None
        metadata = node.get("metadata") or {}
        if metadata.get("path"):
            return str(metadata["path"])
        if node.get("file_id"):
            row = self.storage.row("SELECT path FROM files WHERE file_id=?", (node["file_id"],))
            if row:
                return str(row["path"])
        return None

    def _node_evidence(self, node: dict) -> Evidence:
        repository, commit = self._context()
        is_document = node.get("kind") in {"Document", "DocumentSection", "Requirement",
                                                   "Spec", "ShardDocument"}
        kind = "DOCUMENT_SECTION" if is_document else "CODE_DEFINITION"
        relation = "DOCUMENTS" if is_document else "DEFINES"
        return Evidence.create(
            kind=kind, source_id=str(node.get("file_id") or node["id"]), relation=relation,
            target_id=node["id"], repository=repository, commit=commit,
            generation=int(node.get("generation") or self.graph_generation),
            provenance=("markdown_structure" if is_document else "tree_sitter_syntax"),
            confidence=1.0, source_path=self._source_path(node),
            start_line=node.get("start_line"), end_line=node.get("end_line"),
            summary=f"{node.get('kind')} {node.get('qualified_name') or node.get('name')}",
            fact_id=node["id"], metadata={"entity_kind": node.get("kind"), "direct": True},
        )

    def _edge_evidence(self, edge: dict, nodes: dict[str, dict], *, distance: int = 1) -> Evidence:
        repository, commit = self._context()
        source, target = nodes.get(edge["src_id"]), nodes.get(edge["dst_id"])
        relation = edge["type"]
        if relation == "CALLS":
            kind = "CALL_RELATION"
        elif relation == "REFERENCES":
            kind = "REFERENCE"
        elif relation in CROSS_RELATIONS:
            kind = "CROSS_LAYER_LINK"
        else:
            kind = "DEPENDENCY"
        metadata = dict(edge.get("metadata") or {})
        metadata.update({"fact_id": edge["id"], "direct": distance <= 1, "distance": distance,
                         "resolution_status": "resolved"})
        return Evidence.create(
            kind=kind, source_id=edge["src_id"], relation=relation, target_id=edge["dst_id"],
            repository=repository, commit=commit,
            generation=int(edge.get("generation") or self.graph_generation),
            provenance=str(edge.get("provenance") or "static_analysis"),
            confidence=float(edge.get("confidence") or 0.0), source_path=self._source_path(source),
            start_line=(source or {}).get("start_line"), end_line=(source or {}).get("end_line"),
            summary=(f"{(source or {}).get('qualified_name', edge['src_id'])} {relation} "
                     f"{(target or {}).get('qualified_name', edge['dst_id'])}"),
            fact_id=edge["id"], metadata=metadata,
        )

    def _raw_reference_evidence(self, row: dict) -> Evidence:
        repository, commit = self._context()
        target = row.get("resolved_symbol_id") or next(iter(row.get("candidate_symbols") or []),
                                                        f"raw:{row.get('raw_name', '')}")
        owner = self.view.by_ids("Node", [row.get("owner_symbol_id")])
        source = decode_row(owner[0]) if owner else None
        return Evidence.create(
            kind="REFERENCE", source_id=row["owner_symbol_id"],
            relation=row.get("reference_type") or "REFERENCES", target_id=target,
            repository=repository, commit=commit,
            generation=int(row.get("generation") or self.graph_generation),
            provenance=str(row.get("provenance") or "tree_sitter_syntax"),
            confidence=float(row.get("confidence") or 0.0),
            source_path=self._source_path(source), start_line=row.get("start_line"),
            end_line=row.get("end_line"), summary=f"reference {row.get('raw_name')}",
            fact_id=row["id"], metadata={"fact_id": row["id"],
                "resolution_status": row.get("status"),
                "candidate_symbols": row.get("candidate_symbols") or [], "direct": True},
        )

    def _raw_link_evidence(self, row: dict) -> Evidence:
        repository, commit = self._context()
        targets = row.get("candidate_targets") or []
        target = row.get("resolved_target_id") or next(iter(targets), f"raw:{row.get('raw_anchor', '')}")
        source_rows = self.view.by_ids("Node", [row["source_node_id"]])
        source = decode_row(source_rows[0]) if source_rows else None
        return Evidence.create(
            kind="CROSS_LAYER_LINK", source_id=row["source_node_id"],
            relation="CANDIDATE" if row.get("resolution_status") != "resolved" else "DOCUMENTS",
            target_id=target, repository=repository, commit=commit,
            generation=int(row.get("generation") or self.graph_generation),
            provenance=str(row.get("provenance") or "document_anchor"),
            confidence=float(row.get("confidence") or 0.0), source_path=self._source_path(source),
            start_line=(source or {}).get("start_line"), end_line=(source or {}).get("end_line"),
            summary=f"{row.get('resolution_status')} cross-layer anchor {row.get('raw_anchor')}",
            fact_id=row["id"], metadata={"fact_id": row["id"],
                "resolution_status": row.get("resolution_status"), "candidate_targets": targets,
                "resolution_strategy": row.get("resolution_strategy"), "direct": True},
        )

    def find_symbol(self, name: str) -> dict:
        started = time.perf_counter()
        placeholders = ",".join("?" for _ in SYMBOL_KINDS)

        def matches(row: dict) -> bool:
            qualified = row.get("qualified_name", "")
            return row.get("kind") in SYMBOL_KINDS and (
                row.get("name") == name or qualified == name or qualified.endswith(f".{name}")
            )

        rows = self.view.query(
            "Node",
            f"SELECT * FROM nodes WHERE kind IN ({placeholders}) "
            "AND (name=? OR qualified_name=? OR qualified_name LIKE ?)",
            (*SYMBOL_KINDS, name, name, f"%.{name}"), matches,
        )
        rows.sort(key=lambda item: (item["qualified_name"], item["id"]))
        data = [decode_row(row) for row in rows]
        return self._result(data, started, [self._node_evidence(row) for row in data],
                            query_type="symbol", anchor=name)

    @staticmethod
    def _definition_flag(row) -> bool:
        return bool(_row_metadata(row).get("definition"))

    def _resolve_candidates(self, symbol: str):
        matches = lambda row: (
            row.get("id") == symbol or row.get("qualified_name") == symbol
            or row.get("name") == symbol
        )
        rows = self.view.query(
            "Node", "SELECT * FROM nodes WHERE id=? OR qualified_name=? OR name=?",
            (symbol, symbol, symbol), matches,
        )
        if not rows:
            return None, []
        chosen = min(rows, key=lambda row: (
            0 if row["id"] == symbol else 1 if row["qualified_name"] == symbol else 2,
            row["qualified_name"], row["id"],
        ))
        if len(rows) > 1:
            # C declaration/definition preference: when the same name matches
            # declarations and exactly one implementation definition, prefer
            # the definition. Python nodes carry no `definition` flag, so this
            # can only fire for C/C++ symbols. Multiple definitions keep the
            # deterministic legacy choice (ambiguity is surfaced by
            # get_definition, never silently resolved).
            functions = [row for row in rows
                         if row.get("kind") in {"Function", "Method"}]
            definitions = [row for row in functions if self._definition_flag(row)]
            declarations = [row for row in functions
                            if not self._definition_flag(row)]
            if len(definitions) == 1 and declarations:
                chosen = definitions[0]
        return chosen, rows

    def _resolve(self, symbol: str) -> dict | None:
        chosen, _ = self._resolve_candidates(symbol)
        return chosen

    def _definition_core(self, symbol: str) -> tuple[dict, list[dict]]:
        started = time.perf_counter()
        chosen, candidates = self._resolve_candidates(symbol)
        data = decode_row(chosen) if chosen else None
        result = self._result(data, started, [self._node_evidence(data)] if data else [],
                              query_type="definition", anchor=symbol)
        if chosen is not None and len(candidates) > 1:
            functions = [row for row in candidates
                         if row.get("kind") in {"Function", "Method"}]
            definitions = [row for row in functions if self._definition_flag(row)]
            declarations = [row for row in functions
                            if not self._definition_flag(row)]
            if len(definitions) == 1 and declarations:
                result["related_declarations"] = [
                    decode_row(row) for row in
                    sorted(declarations, key=lambda row: (row["qualified_name"], row["id"]))]
            elif len(definitions) > 1:
                result["definition_ambiguous"] = True
                result["definition_candidates"] = [
                    {"symbol_id": row["id"], "kind": row["kind"],
                     "qualified_name": row["qualified_name"]}
                    for row in sorted(definitions, key=lambda row: (row["qualified_name"], row["id"]))]
        return result, candidates

    def get_definition(self, symbol: str) -> dict:
        return self._definition_core(symbol)[0]

    def _neighbors(self, symbol: str, edge_type: str, incoming: bool,
                   anchor_row: dict | None = None) -> dict:
        started = time.perf_counter()
        anchor = anchor_row if anchor_row is not None else self._resolve(symbol)
        if not anchor:
            return self._result([], started)
        edge_column, node_column = ("dst_id", "src_id") if incoming else ("src_id", "dst_id")
        edges = self.view.query(
            "Edge", f"SELECT * FROM edges WHERE {edge_column}=? AND type=?",
            (anchor["id"], edge_type),
            lambda row: row.get(edge_column) == anchor["id"] and row.get("type") == edge_type,
        )
        nodes = {row["id"]: row for row in self.view.by_ids(
            "Node", (edge[node_column] for edge in edges)
        )}
        result = []
        evidence = []
        decoded_anchor = decode_row(anchor)
        decoded_nodes = {node_id: decode_row(node) for node_id, node in nodes.items()}
        evidence_nodes = {anchor["id"]: decoded_anchor, **decoded_nodes}
        for edge in edges:
            node = nodes.get(edge[node_column])
            if node is None:
                continue
            item = dict(node)
            item["relation"], item["edge_metadata"] = edge["type"], edge["metadata"]
            result.append(decode_row(item))
            evidence.append(self._edge_evidence(decode_row(edge), evidence_nodes))
        result.sort(key=lambda item: (item["qualified_name"], item["id"]))
        direction = "callers" if edge_type == "CALLS" and incoming else (
            "callees" if edge_type == "CALLS" else "references")
        return self._result(result, started, evidence, query_type=direction, anchor=symbol)

    def get_callers(
        self, symbol: str, *, include_ambiguous: bool = False,
        include_test: bool = False,
    ) -> dict:
        started = time.perf_counter()
        anchor, candidates = self._resolve_candidates(symbol)
        if anchor is None:
            result = self._result([], started, query_type="callers", anchor=symbol)
        else:
            language = str(anchor.get("language") or "")
            c_family = (anchor.get("kind") in {"Function", "Method"}
                        and language in {"c", "cpp"})
            if not c_family:
                result = self._neighbors(symbol, "CALLS", True)
            else:
                anchor, candidates, anchor_test_excluded = (
                    self._prefer_production_anchor(symbol, anchor, candidates))
                (group, limitation, group_test_excluded,
                 side_candidates) = self._logical_function_group(
                     anchor, candidates)
                test_excluded = anchor_test_excluded + group_test_excluded
                if len(group) <= 1 and not limitation:
                    result = self._neighbors(symbol, "CALLS", True,
                                             anchor_row=anchor)
                else:
                    result = self._group_callers(
                        anchor, group, limitation, started, symbol,
                        test_excluded=test_excluded)
                    exact_id = any(str(row.get("id")) == symbol
                                   for row in candidates)
                    if not exact_id and len(group) < side_candidates:
                        result = self._ambiguous_by_name(
                            result, anchor, group, candidates)
        if not include_test:
            self._exclude_test_callers(result)
        if include_ambiguous:
            possible, pc_meta = self._possible_callers_strict(symbol)
            if not include_test:
                kept = [item for item in possible if not item.get("caller_is_test")]
                excluded = len(possible) - len(kept)
                pc_meta["returned"] = len(kept)
                pc_meta["test_excluded"] = excluded
                possible = kept
            result["possible_callers"] = possible
            result["possible_callers_meta"] = pc_meta
        return result

    def _prefer_production_anchor(self, symbol: str, anchor: dict,
                                  candidates: list[dict]):
        """Never anchor a by-name callers query on a test node (#210).

        An exact `symbol:<id>` request is honoured as-is. Otherwise a test
        node never wins over a production node that shares the name: a mock
        or spy is a different function, so the production answer must not be
        anchored on it. Returns the anchor, the unchanged candidate list and
        how many test candidates were passed over.
        """
        if anchor is None or any(str(row.get("id")) == symbol
                                 for row in candidates):
            return anchor, candidates, 0
        if not _row_is_test(anchor):
            return anchor, candidates, 0
        production = [row for row in candidates if not _row_is_test(row)]
        if not production:
            return anchor, candidates, 0
        chosen = min(production, key=lambda row: (
            0 if row.get("qualified_name") == symbol else 1,
            row.get("qualified_name"), row.get("id")))
        functions = [row for row in production
                     if row.get("kind") in {"Function", "Method"}]
        definitions = [row for row in functions if self._definition_flag(row)]
        declarations = [row for row in functions
                        if not self._definition_flag(row)]
        if len(definitions) == 1 and declarations:
            chosen = definitions[0]
        return chosen, candidates, len(candidates) - len(production)

    def _logical_function_group(self, anchor: dict, candidates: list[dict]):
        """The C/C++ decl/def group the callers anchor belongs to (#189).

        Candidates from the symbol ladder cover the requested name; the
        qualified-name query adds the declaration/definition siblings that a
        `symbol:<id>` anchor would otherwise miss. Test code never joins a
        production group and production code never joins a test group
        (#210): a same-named mock or spy is a different function, not a
        second definition. Returns *(group, limitation, test_excluded,
        side_candidates)*, where `side_candidates` counts the same-side
        candidates the group was allowed to consider.
        """
        rows = self.view.query(
            "Node", "SELECT * FROM nodes WHERE kind=? AND qualified_name=?",
            (anchor.get("kind"), anchor.get("qualified_name")),
            lambda row: row.get("kind") == anchor.get("kind")
            and row.get("qualified_name") == anchor.get("qualified_name"),
        )
        side = _row_is_test(anchor)
        kept: list[dict] = []
        seen: set[str] = set()
        excluded = 0
        for row in (*candidates, *rows):
            row_id = str(row.get("id"))
            if row_id in seen:
                continue
            seen.add(row_id)
            if _row_is_test(row) != side:
                excluded += 1
                continue
            kept.append(row)
        group, limitation = logical_function_group(anchor, kept)
        return group, limitation, excluded, len(kept)

    @staticmethod
    def _ambiguous_by_name(result: dict, anchor: dict, group: list[dict],
                           candidates: list[dict]) -> dict:
        """A by-name callers query that spans several groups answers nothing.

        The name ladder used to anchor on one deterministic node, so a
        by-name query silently reported another same-named function's
        callers (#211). The group coverage is still computed for auditing,
        but no caller is attributed and `caller_group.target_ambiguous`
        tells the consumer to re-ask with a `symbol:<id>` anchor; the other
        same-side anchors are listed in `other_anchors`.
        """
        group_ids = {str(node["id"]) for node in group}
        side = _row_is_test(anchor)
        others = sorted({
            str(row.get("id")) for row in candidates
            if _row_is_test(row) == side and str(row.get("id")) not in group_ids
        })
        result["data"] = []
        result["evidence"] = []
        result["returned_evidence_ids"] = []
        result["returned_evidence_count"] = 0
        result["bundle_size"] = len(json.dumps([], ensure_ascii=False))
        block = result.setdefault("caller_group", {})
        block["target_ambiguous"] = True
        block["other_anchors"] = others
        return result

    def _unreachable_candidates(self, reference: dict,
                                candidate_ids: set[str]) -> set[str]:
        """Candidates a reference provably cannot bind to.

        A C/C++ function with internal linkage (`static`) defined in a
        source file is invisible to every other translation unit, so it
        cannot be the target of a call recorded in a different file. A
        header stays conservative: a static declared in an included header
        may be visible to the caller.
        """
        ids = sorted(candidate_ids)
        if not ids:
            return set()
        nodes = {str(row["id"]): row for row in self.view.by_ids("Node", ids)}
        reference_file = str(reference.get("file_id") or "")
        unreachable: set[str] = set()
        for candidate_id in ids:
            node = nodes.get(candidate_id)
            if node is None:
                continue
            metadata = _row_metadata(node)
            if str(metadata.get("linkage") or "") != "internal":
                continue
            if str(node.get("file_id") or "") == reference_file:
                continue
            relative = str(metadata.get("relative_path") or "").lower()
            if relative.endswith((".h", ".hh", ".hpp", ".hxx", ".inc")):
                continue
            unreachable.add(candidate_id)
        return unreachable

    def _group_callers(
        self, anchor: dict, group: list[dict], limitation: str,
        started: float, symbol: str, *, test_excluded: int = 0,
    ) -> dict:
        """Callers of every safe declaration/definition member, deduplicated.

        Edge-derived callers keep their resolved provenance. Ambiguous CALLS
        references are admitted only when *all* their candidates are members
        of this group -- a call that also names an overload or a different
        same-name function stays out (counted in the coverage block) instead
        of being attributed to the wrong target.
        """
        group_by_id = {str(node["id"]): node for node in group}
        group_ids = sorted(group_by_id)
        edges: dict[str, dict] = {}
        for target_id in group_ids:
            for edge in self.view.query(
                "Edge", "SELECT * FROM edges WHERE dst_id=? AND type='CALLS'",
                (target_id,),
                lambda row, target_id=target_id: (
                    row.get("dst_id") == target_id and row.get("type") == "CALLS"),
            ):
                edges[str(edge["id"])] = edge
        ordered_edges = sorted(
            edges.values(),
            key=lambda edge: (str(edge.get("src_id")), str(edge.get("dst_id")),
                              str(edge.get("id"))),
        )
        caller_rows = {
            str(row["id"]): row for row in self.view.by_ids(
                "Node", (edge["src_id"] for edge in ordered_edges))
        }
        evidence_nodes = {
            **{node_id: decode_row(row) for node_id, row in caller_rows.items()},
            **{node_id: decode_row(row) for node_id, row in group_by_id.items()},
        }
        callers: dict[str, dict] = {}
        evidence: list[Evidence] = []
        evidence_ids: set[str] = set()

        def add_evidence(item: Evidence) -> None:
            if item.evidence_id not in evidence_ids:
                evidence_ids.add(item.evidence_id)
                evidence.append(item)

        def caller_item(node: dict) -> dict:
            item = callers.get(str(node["id"]))
            if item is None:
                item = decode_row(node)
                item["relation"] = "CALLS"
                item["caller_targets"] = []
                item["caller_references"] = []
                callers[str(node["id"])] = item
            return item

        for edge in ordered_edges:
            node = caller_rows.get(str(edge.get("src_id")))
            if node is None:
                continue
            item = caller_item(node)
            target = str(edge.get("dst_id"))
            if target not in item["caller_targets"]:
                item["caller_targets"].append(target)
                item["caller_targets"].sort()
            decoded_edge = decode_row(edge)
            metadata = decoded_edge.get("metadata") or {}
            item["edge_metadata"] = metadata
            item["caller_references"].append({
                "raw_reference_id": metadata.get("raw_reference_id"),
                "status": "resolved",
                "resolution": metadata.get("resolution"),
                "targets": [target],
            })
            add_evidence(self._edge_evidence(decoded_edge, evidence_nodes))

        ambiguous = 0
        skipped = 0
        unreachable_excluded = 0
        for row in self._ambiguous_group_references(group_ids):
            candidate_ids = _candidate_symbol_ids(row)
            outside = candidate_ids - set(group_ids)
            if outside:
                unreachable = self._unreachable_candidates(row, outside)
                unreachable_excluded += len(unreachable)
                candidate_ids = candidate_ids - unreachable
            hits = sorted(candidate_ids & set(group_ids))
            if not hits:
                continue
            if candidate_ids - set(group_ids):
                skipped += 1
                continue
            owners = self.view.by_ids("Node", [row.get("owner_symbol_id")])
            if not owners:
                skipped += 1
                continue
            owner = owners[0]
            if owner.get("kind") not in {"Function", "Method"}:
                skipped += 1
                continue
            item = caller_item(owner)
            for target in hits:
                if target not in item["caller_targets"]:
                    item["caller_targets"].append(target)
            item["caller_targets"].sort()
            if not item.get("edge_metadata"):
                item["edge_metadata"] = {
                    "raw_reference_id": row.get("id"),
                    "resolution": row.get("resolution_strategy"),
                    "reference_status": "ambiguous",
                }
            item["caller_references"].append({
                "raw_reference_id": row.get("id"),
                "status": "ambiguous",
                "resolution": row.get("resolution_strategy"),
                "targets": hits,
            })
            add_evidence(self._raw_reference_evidence(decode_row(row)))
            ambiguous += 1

        data = sorted(
            callers.values(),
            key=lambda item: (str(item.get("qualified_name") or ""),
                              str(item.get("id") or "")),
        )
        result = self._result(data, started, evidence, query_type="callers",
                              anchor=symbol)
        result["caller_group"] = {
            "anchor": str(anchor["id"]),
            "members": group_ids,
            "limitation": limitation or None,
            "ambiguous_references": ambiguous,
            "skipped_ambiguous_references": skipped,
            "test_excluded": test_excluded,
            "unreachable_candidates_excluded": unreachable_excluded,
        }
        return result

    def _ambiguous_group_references(self, group_ids: list[str]) -> list[dict]:
        if not group_ids:
            return []
        clauses = " OR ".join("candidate_symbols LIKE ?" for _ in group_ids)
        params = tuple(f"%{group_id}%" for group_id in group_ids)
        wanted = set(group_ids)
        return self.view.query(
            "RawReference",
            "SELECT * FROM raw_references WHERE reference_type='CALLS' "
            f"AND status='ambiguous' AND ({clauses})",
            params,
            lambda row: row.get("reference_type") == "CALLS"
            and row.get("status") == "ambiguous"
            and bool(_candidate_symbol_ids(row) & wanted),
        )


    @staticmethod
    def _exclude_test_callers(result: dict) -> None:
        """Drop test-code callers from a production callers answer (S2 #190).

        Only caller nodes marked `is_test` are removed; a graph indexed before
        the marker existed has no marker and keeps its legacy answer (rebuild
        materializes it). Evidence for the removed edges is dropped too, so a
        production answer does not cite test code.
        """
        data = result.get("data") or []
        excluded = {
            item["id"] for item in data
            if (item.get("metadata") or {}).get("is_test")
        }
        if not excluded:
            return
        result["data"] = [item for item in data if item["id"] not in excluded]
        evidence = result.get("evidence") or []
        kept = [item for item in evidence
                if item.get("source_id") not in excluded]
        if len(kept) != len(evidence):
            result["evidence"] = kept
            result["returned_evidence_ids"] = [
                item["evidence_id"] for item in kept]
            result["returned_evidence_count"] = len(kept)
            result["bundle_size"] = len(json.dumps(kept, ensure_ascii=False))
        result["test_filter"] = {
            "include_test": False,
            "excluded_callers": len(excluded),
        }

    def _possible_callers_strict(
        self, symbol: str, *, max_results: int = 200,
    ) -> tuple[list[dict], dict]:
        """Strict multi-target resolution for include_ambiguous=True.

        Unlike _resolve (which deterministically picks one node), this
        method reports target_ambiguous when the symbol matches multiple
        independent nodes (e.g. overloaded methods). Only a unique match
        proceeds to the ambiguous CALLS candidate query.

        Match priority:
        1. Exact nodes.id (for `symbol:<sha256>` queries)
        2. Exact qualified_name
        3. qualified_name endswith `.<symbol>` (must be unique)"""
        # Priority 1: exact nodes.id
        if symbol.startswith("symbol:"):
            node_rows = self.view.by_ids("Node", [symbol])
            matching = [decode_row(n) for n in node_rows
                        if n and n.get("kind") in SYMBOL_KINDS]
            if len(matching) == 1:
                target_id = matching[0]["id"]
                return self._query_ambiguous_for_target(target_id, max_results)
            return [], {"total": 0, "returned": 0, "truncated": False,
                        "target_ambiguous": len(matching) > 1}

        # Priority 2: exact qualified_name
        exact = self.view.query(
            "Node", "SELECT * FROM nodes WHERE qualified_name=?",
            (symbol,), lambda row: row.get("kind") in SYMBOL_KINDS,
        )
        if len(exact) == 1:
            target_id = exact[0]["id"]
            return self._query_ambiguous_for_target(target_id, max_results)
        if len(exact) > 1:
            return [], {"total": 0, "returned": 0, "truncated": False,
                        "target_ambiguous": True}

        # Priority 3: qualified_name endswith (must be unique)
        suffix = "." + symbol if "." in symbol else symbol
        broad = self.view.query(
            "Node", "SELECT * FROM nodes WHERE qualified_name LIKE '%' || ?",
            (suffix,), lambda row: row.get("kind") in SYMBOL_KINDS,
        )
        if len(broad) == 1:
            target_id = broad[0]["id"]
            return self._query_ambiguous_for_target(target_id, max_results)
        if len(broad) > 1:
            return [], {"total": 0, "returned": 0, "truncated": False,
                        "target_ambiguous": True}
        return [], {"total": 0, "returned": 0, "truncated": False}

    def _query_ambiguous_for_target(
        self, target_id: str, max_results: int,
    ) -> tuple[list[dict], dict]:
        """Query ambiguous CALLS raw_references for a resolved target."""
        rows = self.view.query(
            "RawReference",
            "SELECT * FROM raw_references WHERE reference_type='CALLS' "
            "AND status='ambiguous'",
            (),
            lambda row: True,
        )
        candidates = []
        for row in rows:
            try:
                cand_ids = json.loads(row["candidate_symbols"])
            except (json.JSONDecodeError, TypeError, KeyError):
                continue
            if target_id not in cand_ids:
                continue
            caller_nodes = self.view.by_ids("Node", [row["owner_symbol_id"]])
            caller_node = None
            for cn in caller_nodes:
                if cn.get("id") == row["owner_symbol_id"]:
                    caller_node = cn
                    break
            if caller_node is None:
                continue
            decoded = decode_row(caller_node)
            if decoded.get("kind") not in ("Method", "Function"):
                continue
            file_rows = self.storage.rows(
                "SELECT path FROM files WHERE file_id=?", (row["file_id"],))
            file_path = file_rows[0]["path"] if file_rows else ""
            metadata = {}
            try:
                metadata = json.loads(row["metadata"])
            except (json.JSONDecodeError, TypeError):
                pass
            candidates.append({
                "caller_symbol_id": row["owner_symbol_id"],
                "caller_qualified_name": decoded.get("qualified_name", ""),
                "caller_kind": decoded.get("kind", ""),
                "caller_is_test": bool((decoded.get("metadata") or {}).get("is_test")),
                "caller_test_role": (decoded.get("metadata") or {}).get("test_role"),
                "source_file": file_path,
                "source_line": row.get("start_line"),
                "raw_reference_id": row["id"],
                "target_candidate_symbol_id": target_id,
                "resolution_status": "ambiguous",
                "evidence_level": "candidate",
                "candidate_symbols": cand_ids,
                "resolution_strategy": row.get("resolution_strategy", ""),
                "receiver_shape": metadata.get("receiver_shape"),
                "demote_reason": metadata.get("demote_reason"),
            })
        candidates.sort(key=lambda c: (c["source_file"], c["source_line"] or 0,
                                       c["caller_qualified_name"],
                                       c["raw_reference_id"]))
        seen: set[str] = set()
        deduped = []
        for c in candidates:
            if c["raw_reference_id"] not in seen:
                seen.add(c["raw_reference_id"])
                deduped.append(c)
        truncated = len(deduped) > max_results
        meta = {"total": len(deduped), "returned": min(len(deduped), max_results),
                "truncated": truncated, "target_id": target_id}
        return deduped[:max_results], meta

    def get_callees(self, symbol: str) -> dict:
        return self._neighbors(symbol, "CALLS", False)

    def get_references(self, symbol: str) -> dict:
        return self._neighbors(symbol, "REFERENCES", True)

    def get_raw_references(
        self, *, raw_name: str | None = None, file_id: str | None = None,
        owner_symbol_id: str | None = None, resolved_symbol_id: str | None = None,
        status: str | None = None, match: str = "exact",
        limit: int | None = None, max_bytes: int | None = None,
    ) -> dict:
        """Bounded, named raw-reference query.

        ``match`` is case-sensitive ``exact`` / ``prefix`` / ``substring``.
        ``limit`` bounds the returned records; ``max_bytes`` bounds the
        serialized ``data + evidence`` payload (the envelope itself is not
        counted). Both bounds are stable: rows are sorted by
        ``(file_id, start_line, id)`` before either bound is applied, and an
        overlay's ADD/UPDATE/DELETE is merged before the bound.
        """
        started = time.perf_counter()
        if match not in RAW_REFERENCE_MATCH_MODES:
            raise ValueError(
                f"unsupported raw-name match mode: {match!r}; "
                f"expected one of {RAW_REFERENCE_MATCH_MODES}"
            )
        if match != "exact" and raw_name is None:
            raise ValueError("match=prefix/substring requires raw_name")
        if limit is not None and limit < 0:
            raise ValueError("limit must be >= 0")
        if max_bytes is not None and max_bytes < 0:
            raise ValueError("max_bytes must be >= 0")

        clauses: list[str] = []
        params: list = []
        if raw_name is not None:
            clause, values = _raw_name_clause(match, raw_name)
            clauses.append(clause)
            params.extend(values)
        for column, value in (
            ("file_id", file_id),
            ("owner_symbol_id", owner_symbol_id),
            ("resolved_symbol_id", resolved_symbol_id),
            ("status", status),
        ):
            if value is not None:
                clauses.append(f"{column}=?")
                params.append(value)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        base_sql = "SELECT * FROM raw_references" + where

        total_row = self.storage.row(
            "SELECT COUNT(*) AS count FROM raw_references" + where, tuple(params))
        total = int(total_row["count"]) if total_row else 0
        has_overlays = bool(self.view.layers)
        if limit is not None and not has_overlays:
            # No overlay means SQL can safely bound the base scan. Overlay
            # ADD/UPDATE/DELETE must be merged first, so that path fetches the
            # effective rows and applies the bound after the merge.
            sql = base_sql + " ORDER BY file_id, COALESCE(start_line, 0), id LIMIT ?"
            query_params = tuple(params) + (limit,)
        else:
            sql = base_sql
            query_params = tuple(params)

        def predicate(row: dict) -> bool:
            if raw_name is not None and not _raw_name_matches(row, match, raw_name):
                return False
            return all(
                row.get(column) == value
                for column, value in (
                    ("file_id", file_id),
                    ("owner_symbol_id", owner_symbol_id),
                    ("resolved_symbol_id", resolved_symbol_id),
                    ("status", status),
                )
                if value is not None
            )

        rows = self.view.query("RawReference", sql, query_params, predicate)
        rows.sort(key=lambda row: (row["file_id"], row.get("start_line") or 0, row["id"]))
        if has_overlays:
            total = len(rows)

        selected = rows if limit is None else rows[:limit]
        data: list[dict] = []
        evidence: list[Evidence] = []
        payload_bytes = 0
        for row in selected:
            item = decode_row(row)
            item_evidence = self._raw_reference_evidence(row)
            if max_bytes is None:
                data.append(item)
                evidence.append(item_evidence)
                continue
            trial_data = data + [item]
            trial_evidence = evidence + [item_evidence]
            trial_bytes = _bounded_payload_bytes(trial_data, trial_evidence)
            if trial_bytes > max_bytes:
                break
            data, evidence, payload_bytes = trial_data, trial_evidence, trial_bytes
        if max_bytes is not None:
            # payload_bytes was accumulated inside the bounded loop.
            pass
        elif limit is not None:
            payload_bytes = _bounded_payload_bytes(data, evidence)
        else:
            # No bound was requested: do not pay an extra full payload
            # serialization just to report a byte count. Existing unbounded
            # callers keep their original cost; bounded callers get `bytes`.
            payload_bytes = None

        truncated = len(data) < total
        result = self._result(
            data, started, evidence, query_type="raw_references",
            anchor=raw_name or resolved_symbol_id or "",
        )
        result["raw_references"] = {
            "match": match,
            "limit": limit,
            "max_bytes": max_bytes,
            "max_bytes_scope": "data+evidence",
            "returned": len(data),
            "total": total,
            "truncated": truncated,
            "bytes": payload_bytes,
        }
        return result

    MAX_CALL_CANDIDATES = 8
    MAX_CALL_SITES = 16

    def get_call_semantics(self, symbol: str) -> dict:
        """Bounded per-symbol call-site classification (direct/indirect/unresolved)."""
        started = time.perf_counter()
        node = self._resolve(symbol)
        if not node:
            return self._result({"counts": {}, "sites": []}, started,
                                query_type="call_semantics", anchor=symbol)
        raw = [
            row for row in self.get_raw_references(owner_symbol_id=node["id"])["data"]
            if row.get("reference_type") == "CALLS"
        ]
        target_ids = {
            row["resolved_symbol_id"] for row in raw if row.get("resolved_symbol_id")}
        candidate_ids = {
            candidate for row in raw
            for candidate in (row.get("candidate_symbols") or [])}
        names = {
            row["id"]: row["name"] for row in self.view.by_ids(
                "Node", target_ids | candidate_ids)
        } if (target_ids or candidate_ids) else {}
        file_ids = {row["file_id"] for row in raw}
        paths = {}
        for row in self.view.by_ids("Node", file_ids):
            metadata = row.get("metadata") or {}
            if isinstance(metadata, str):
                try:
                    metadata = json.loads(metadata)
                except ValueError:
                    metadata = {}
            paths[row["id"]] = metadata.get("relative_path", "")
        counts: dict[str, int] = {}
        sites = []
        for row in raw:
            kind = (row.get("metadata") or {}).get("call_kind") or "unknown"
            status = row.get("status")
            if kind == "indirect":
                semantic = "indirect"
            elif status == "resolved":
                semantic = "direct"
            elif status == "ambiguous":
                semantic = "ambiguous"
            else:
                semantic = "unresolved"
            counts[semantic] = counts.get(semantic, 0) + 1
            resolved_id = row.get("resolved_symbol_id")
            candidate_names = [
                names.get(candidate, candidate)
                for candidate in (row.get("candidate_symbols") or [])
            ][:self.MAX_CALL_CANDIDATES]
            sites.append({
                "file": paths.get(row["file_id"], ""),
                "line": row.get("start_line"),
                "call_kind": kind,
                "class": semantic,
                "callee": row.get("raw_name"),
                "target": names.get(resolved_id) if resolved_id else None,
                "candidates": candidate_names,
            })
        return self._result(
            {"counts": counts, "sites": sites[:self.MAX_CALL_SITES]}, started,
            query_type="call_semantics", anchor=node["id"])

    def get_analysis_summary(self, symbol: str) -> dict:
        """Compact, read-only symbol context: definition span, call groups and
        AST/CFG shape summaries from existing analyzer state. Never builds."""
        started = time.perf_counter()
        anchor = self._resolve(symbol)
        if not anchor:
            return self._result({}, started, query_type="analysis_summary",
                                anchor=symbol)
        decoded = decode_row(anchor)
        metadata = decoded.get("metadata") or {}
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except ValueError:
                metadata = {}
        summary = {
            "symbol_id": anchor["id"],
            "file": metadata.get("relative_path", ""),
            "lines": [decoded.get("start_line"), decoded.get("end_line")],
        }
        calls = self.get_call_semantics(anchor["id"])["data"]
        grouped = {"direct": [], "indirect": [], "unresolved": [], "ambiguous": []}
        ambiguous_sites: dict[str, dict] = {}
        for site in calls.get("sites", []):
            bucket = site["class"]
            if bucket == "ambiguous":
                entry = ambiguous_sites.setdefault(
                    site["callee"],
                    {"callee": site["callee"],
                     "candidate_count": len(site["candidates"]), "sites": 0})
                entry["sites"] += 1
                entry["candidate_count"] = max(
                    entry["candidate_count"], len(site["candidates"]))
            elif site["callee"] not in grouped[bucket]:
                grouped[bucket].append(site["callee"])
        grouped["direct"] = sorted(grouped["direct"])
        grouped["indirect"] = sorted(grouped["indirect"])
        grouped["unresolved"] = sorted(grouped["unresolved"])
        grouped["ambiguous"] = [
            ambiguous_sites[name] for name in sorted(ambiguous_sites)]
        summary["calls"] = grouped
        summary["call_counts"] = calls.get("counts", {})
        repository = self.storage.repository()
        root_path = repository["root_path"] if repository else None
        for feature in ("ast", "cfg"):
            section = {"status": "not_built"}
            if root_path:
                result = query_analysis(root_path, feature,
                                        symbol_id=anchor["id"],
                                        database=self.storage.path)
                section = {"status": result["status"]}
                if result["status"] == "available":
                    if feature == "ast":
                        root_tree = result.get("root")
                        section["node_count"] = (
                            _count_tree(root_tree) if root_tree
                            else len(result.get("nodes", [])))
                    else:
                        edge_kinds, node_kinds = {}, {}
                        for edge in result["edges"]:
                            edge_kinds[edge["kind"]] = edge_kinds.get(edge["kind"], 0) + 1
                        for node in result["nodes"]:
                            node_kinds[node["kind"]] = node_kinds.get(node["kind"], 0) + 1
                        section.update({
                            "node_count": len(result["nodes"]),
                            "edge_count": len(result["edges"]),
                            "branches": edge_kinds.get("true", 0) + edge_kinds.get("false", 0),
                            "switch_cases": node_kinds.get("case", 0),
                            "fallthroughs": edge_kinds.get("fallthrough", 0),
                            "returns": edge_kinds.get("return", 0),
                            "calls": node_kinds.get("callsite", 0),
                            "gotos": edge_kinds.get("goto", 0),
                            "loop_back_edges": edge_kinds.get("back", 0),
                        })
            summary[feature] = section
        return self._result(summary, started, query_type="analysis_summary",
                            anchor=anchor["id"])

    def get_evidence_links(
        self, *, source_node_id: str | None = None,
        resolved_target_id: str | None = None, status: str | None = None,
        anchor_type: str | None = None,
    ) -> dict:
        started = time.perf_counter()
        filters = {"source_node_id": source_node_id, "resolved_target_id": resolved_target_id,
                   "resolution_status": status, "anchor_type": anchor_type}
        active = {key: value for key, value in filters.items() if value is not None}
        where = " AND ".join(f"{key}=?" for key in active)
        sql = "SELECT * FROM raw_evidence_links" + (f" WHERE {where}" if where else "")
        rows = self.view.query(
            "RawEvidenceLink", sql, tuple(active.values()),
            lambda row: all(row.get(key) == value for key, value in active.items()),
        )
        rows.sort(key=lambda row: (row["source_node_id"], row["raw_anchor"], row["id"]))
        data = [decode_row(row) for row in rows]
        return self._result(data, started, [self._raw_link_evidence(row) for row in data],
                            query_type="cross_layer_evidence",
                            anchor=source_node_id or resolved_target_id or status or "")

    def _cross_layer_neighbors(self, anchor: str, relations: set[str], incoming: bool) -> dict:
        started = time.perf_counter()
        node = self._resolve(anchor)
        if not node:
            return self._result([], started)
        edge_column, node_column = (("dst_id", "src_id") if incoming
                                    else ("src_id", "dst_id"))
        ordered_relations = sorted(relations)
        placeholders = ",".join("?" for _ in ordered_relations)
        edges = self.view.query(
            "Edge", f"SELECT * FROM edges WHERE {edge_column}=? AND type IN ({placeholders})",
            (node["id"], *ordered_relations),
            lambda row: row.get(edge_column) == node["id"] and row.get("type") in relations,
        )
        targets = {row["id"]: row for row in self.view.by_ids(
            "Node", (edge[node_column] for edge in edges)
        )}
        result = []
        evidence = []
        decoded_node = decode_row(node)
        decoded_targets = {node_id: decode_row(target) for node_id, target in targets.items()}
        evidence_nodes = {node["id"]: decoded_node, **decoded_targets}
        for edge in edges:
            target = targets.get(edge[node_column])
            if target:
                item = decode_row(target)
                item["relation"] = edge["type"]
                item["edge_metadata"] = decode_row(edge).get("metadata", {})
                result.append(item)
                evidence.append(self._edge_evidence(decode_row(edge), evidence_nodes))
        result.sort(key=lambda item: (item["qualified_name"], item["id"]))
        return self._result(result, started, evidence, query_type="cross_layer",
                            anchor=anchor)

    def get_implemented_code(self, requirement: str) -> dict:
        return self._cross_layer_neighbors(requirement, {"IMPLEMENTED_BY"}, False)

    def get_requirements(self, symbol: str) -> dict:
        result = self._cross_layer_neighbors(symbol, {"IMPLEMENTED_BY"}, True)
        result["data"] = [item for item in result["data"] if item.get("kind") == "Requirement"]
        return result

    def get_document_targets(self, document: str) -> dict:
        return self._cross_layer_neighbors(
            document, {"DESCRIBES", "CONSTRAINS", "IMPLEMENTED_BY", "VERIFIED_BY",
                       "BELONGS_TO", "DOCUMENTS"}, False,
        )

    def _shard(self, shard: str) -> dict | None:
        rows = self.view.query(
            "Shard", "SELECT * FROM shards WHERE shard_id=? OR path=?", (shard, shard),
            lambda row: row.get("shard_id") == shard or row.get("path") == shard,
        )
        return decode_row(min(rows, key=lambda row: (row["path"], row["shard_id"]))) if rows else None

    def _shard_edge_evidence(self, edge: dict, source_path: str | None = None) -> Evidence:
        repository, commit = self._context()
        return Evidence.create(
            kind="SHARD_RELATION", source_id=edge["src_shard_id"],
            relation=edge["edge_type"], target_id=edge["dst_shard_id"],
            repository=repository, commit=commit, generation=self.graph_generation,
            provenance="shard_boundary", confidence=1.0, source_path=source_path,
            start_line=None, end_line=None,
            summary=f"{edge['src_shard_id']} {edge['edge_type']} {edge['dst_shard_id']}",
            fact_id=edge["edge_id"], metadata={"fact_id": edge["edge_id"],
                "boundary_relevant": True, "direct": True},
        )

    def _boundary(self, shard: str, dependents: bool) -> dict:
        started = time.perf_counter()
        anchor = self._shard(shard)
        if not anchor:
            return self._result([], started)
        source, target = (("dst_shard_id", "src_shard_id") if dependents
                          else ("src_shard_id", "dst_shard_id"))
        edges = self.view.query(
            "BoundaryEdge", f"SELECT * FROM shard_edges WHERE {source}=?",
            (anchor["shard_id"],), lambda row: row.get(source) == anchor["shard_id"],
        )
        rows = self.view.by_ids("Shard", {edge[target] for edge in edges})
        rows.sort(key=lambda item: (item["path"], item["shard_id"]))
        data = [decode_row(row) for row in rows]
        evidence = [self._shard_edge_evidence(edge, anchor["path"]) for edge in edges]
        return self._result(data, started, evidence,
                            query_type="dependents" if dependents else "dependencies", anchor=shard)

    def get_dependencies(self, shard: str) -> dict:
        return self._boundary(shard, False)

    def get_dependents(self, shard: str) -> dict:
        return self._boundary(shard, True)

    def get_boundary_references(self, symbol: str) -> dict:
        started = time.perf_counter()
        anchor = self._resolve(symbol)
        if not anchor:
            return self._result([], started)
        references = self.view.query(
            "RawReference", "SELECT * FROM raw_references WHERE resolved_symbol_id=?",
            (anchor["id"],), lambda row: row.get("resolved_symbol_id") == anchor["id"],
        )
        node_ids = {value for reference in references for value in (
            reference.get("owner_symbol_id"), reference.get("resolved_symbol_id")) if value}
        nodes = {row["id"]: row for row in self.view.by_ids("Node", node_ids)}
        rows = [reference for reference in references
                if nodes.get(reference["owner_symbol_id"], {}).get("shard_id")
                != nodes.get(reference["resolved_symbol_id"], {}).get("shard_id")]
        rows.sort(key=lambda row: (row["file_id"], row.get("start_line") or 0, row["id"]))
        data = [decode_row(row) for row in rows]
        return self._result(data, started, [self._raw_reference_evidence(row) for row in data],
                            query_type="boundary_references", anchor=symbol)

    def get_subgraph(self, anchor: str, max_hops: int = 2, max_nodes: int = 100) -> dict:
        if max_hops < 0 or max_nodes < 1:
            raise ValueError("max_hops must be >= 0 and max_nodes must be >= 1")
        started = time.perf_counter()
        root = self._resolve(anchor)
        if not root:
            return self._result({"nodes": [], "edges": []}, started)
        seen, frontier = {root["id"]}, {root["id"]}
        selected: dict[str, dict] = {}
        for _ in range(max_hops):
            if not frontier or len(seen) >= max_nodes:
                break
            placeholders = ",".join("?" for _ in frontier)
            values = tuple(sorted(frontier))
            edges = self.view.query(
                "Edge", f"SELECT * FROM edges WHERE src_id IN ({placeholders}) "
                f"OR dst_id IN ({placeholders})", (*values, *values),
                lambda row: row.get("src_id") in frontier or row.get("dst_id") in frontier,
            )
            next_frontier: set[str] = set()
            for edge in sorted(edges, key=lambda row: row["id"]):
                for other in (edge["src_id"], edge["dst_id"]):
                    if other not in seen and len(seen) < max_nodes:
                        seen.add(other)
                        next_frontier.add(other)
                if edge["src_id"] in seen and edge["dst_id"] in seen:
                    selected[edge["id"]] = decode_row(edge)
            frontier = next_frontier
        nodes = [decode_row(row) for row in self.view.by_ids("Node", seen)]
        node_map = {node["id"]: node for node in nodes}
        edge_values = list(selected.values())
        evidence = [self._node_evidence(node) for node in nodes]
        evidence += [self._edge_evidence(edge, node_map) for edge in edge_values]
        return self._result({"nodes": nodes, "edges": edge_values}, started, evidence[:max_nodes],
                            query_type="subgraph", anchor=anchor)

    @staticmethod
    def _budget(max_evidence: int, max_symbols: int, max_edges: int, max_sections: int,
                max_primary: int | None = None, max_supporting: int | None = None,
                max_total: int | None = None) -> QueryBudget:
        return QueryBudget(max_evidence, max_symbols, max_edges, max_sections,
                           max_primary, max_supporting, max_total)

    @staticmethod
    def _evidence_from(result: dict) -> list[Evidence]:
        return [Evidence(**item) for item in result.get("evidence", [])]

    def _bundle_result(self, bundle: EvidenceBundle, started: float) -> dict:
        value = bundle.to_dict()
        seed = json.dumps([bundle.intent, bundle.anchor, bundle.generation], separators=(",", ":"))
        return {"query_id": f"Q-{hashlib.sha256(seed.encode()).hexdigest()[:20]}",
                "query_type": bundle.intent, "anchor": bundle.anchor,
                "graph_generation": self.graph_generation,
                "query_time_ms": (time.perf_counter() - started) * 1000,
                "returned_evidence_ids": value["returned_evidence_ids"],
                "returned_evidence_count": value["returned_evidence_count"],
                "bundle_size": len(json.dumps(value, ensure_ascii=False)), "bundle": value}

    def _analysis_sections(self, anchor_id: str, features) -> dict:
        repository = self.storage.repository()
        root_path = repository["root_path"] if repository else None
        sections = {}
        for feature in features:
            try:
                result = query_analysis(root_path, feature, symbol_id=anchor_id,
                                        database=self.storage.path)
            except _AnalysisRequestError as error:
                sections[feature] = {"status": "unavailable", "reason": error.code,
                                     "coverage": {"type": "none"},
                                     "nodes": [], "edges": []}
                continue
            section = {"status": result["status"], "reason": result["reason"],
                       "coverage": result["coverage"],
                       "nodes": [], "edges": []}
            if result["status"] == "available":
                nodes = result.get("nodes", [])
                edges = result.get("edges", [])
                total_nodes, total_edges = len(nodes), len(edges)
                truncated = False
                if len(nodes) > ANALYSIS_RESPONSE_NODE_LIMIT:
                    truncated = True
                    kept = {node["analysis_node_id"]
                            for node in nodes[:ANALYSIS_RESPONSE_NODE_LIMIT]}
                    nodes = nodes[:ANALYSIS_RESPONSE_NODE_LIMIT]
                    edges = [edge for edge in edges
                             if edge["src_id"] in kept and edge["dst_id"] in kept]
                section["nodes"] = nodes
                section["edges"] = edges
                section["truncated"] = truncated
                section["returned_nodes"] = len(nodes)
                section["total_nodes"] = total_nodes
                section["returned_edges"] = len(edges)
                section["total_edges"] = total_edges
                if result.get("entry_id") is not None:
                    section["entry_id"] = result["entry_id"]
                    section["exit_id"] = result["exit_id"]
                root = result.get("root")
                if root is not None:
                    total_nodes = _count_tree(root)
                    if total_nodes > ANALYSIS_RESPONSE_NODE_LIMIT:
                        truncated = True
                        root, returned = _prune_tree(root, ANALYSIS_RESPONSE_NODE_LIMIT)
                        section["returned_nodes"] = returned
                    else:
                        section["returned_nodes"] = total_nodes
                    section["total_nodes"] = total_nodes
                    section["truncated"] = truncated
                    section["root"] = root
            sections[feature] = section
        return sections

    def _analysis_v1(self, anchor: dict, features) -> dict:
        requested_features = sorted(features)
        return {
            "version": "analysis-v1",
            "requested_features": requested_features,
            "targets": [{
                "symbol_id": anchor["id"],
                "qualified_name": anchor["qualified_name"],
                "features": self._analysis_sections(anchor["id"], requested_features),
            }],
        }

    @staticmethod
    def _analysis_v1_error(features, code: str, message: str) -> dict:
        return {
            "version": "analysis-v1",
            "requested_features": sorted(features),
            "targets": [],
            "error": {"code": code, "message": message},
        }

    def _task_context_span(self, node: dict, evidence_id: str, commit: str) -> dict | None:
        path = self._source_path(node)
        repository = decode_row(self.storage.repository()) if self.storage.repository() else {}
        root = Path(repository.get("root_path") or "")
        if not path or not root:
            return None
        try:
            lines = (root / path).read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError):
            return None
        start = max(int(node.get("start_line") or 1), 1)
        end = min(max(int(node.get("end_line") or start), start), len(lines))
        # Keep the target line in a bounded, complete source range.
        end = min(end, start + 19)
        before = "\n".join(lines[:start - 1])
        text = "\n".join(lines[start - 1:end])
        start_byte = len((before + ("\n" if before else "")).encode("utf-8"))
        end_byte = start_byte + len(text.encode("utf-8"))
        return {"fact_id": f"span:{commit}:{path}:{start_byte}:{end_byte}",
                "kind": "span", "file": path, "start_line": start, "end_line": end,
                "start_byte": start_byte, "end_byte": end_byte, "content": text,
                "evidence_ids": [evidence_id]}

    @staticmethod
    def _task_context_trim(value: dict) -> dict:
        """Apply the frozen 6,000-byte response cap without partial facts."""
        omitted = {"primary_targets": 0, "relations": 0, "candidates": 0, "source_spans": 0}
        def encoded() -> int:
            return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        # Lowest-ranked items are at the tail of these already deterministic lists.
        for name in ("source_spans", "candidates", "relations", "primary_targets"):
            minimum = 1 if name == "primary_targets" else 0
            while encoded() > 6000 and len(value[name]) > minimum:
                value[name].pop()
                omitted[name] += 1
        value["truncation"] = {"truncated": any(omitted.values()), "omitted": omitted,
                               "max_serialized_chars": 6000}
        return value

    def task_context(self, symbol: str) -> dict:
        """Frozen D9-C2 V0 compact context view for one explicit code symbol."""
        definition = self.get_definition(symbol)
        anchor = definition["data"]
        if not anchor:
            return {"version": "task-context-v0", "status": "not_found", "anchor": symbol,
                    "primary_targets": [], "relations": [], "candidates": [], "source_spans": [],
                    "expansion_handles": [], "truncation": {"truncated": False, "omitted": {},
                    "max_serialized_chars": 6000}}
        repository, commit = self._context()
        anchor_evidence = self._node_evidence(anchor)
        callers, callees, references = (self.get_callers(anchor["id"]),
                                        self.get_callees(anchor["id"]),
                                        self.get_references(anchor["id"]))
        relation_evidence = [*callers["evidence"], *callees["evidence"], *references["evidence"]][:12]
        relations = [{"fact_id": f"relation:{item['relation']}:{item['source_id']}:{item['target_id']}",
                      "kind": "relation", "relation": item["relation"],
                      "source_symbol_id": item["source_id"], "target_symbol_id": item["target_id"],
                      "evidence_ids": [item["evidence_id"]]} for item in relation_evidence]
        related = [*callers["data"], *callees["data"], *references["data"]]
        primary = [{"fact_id": f"symbol:{anchor['id']}", "kind": "symbol",
                    "symbol_id": anchor["id"], "qualified_name": anchor.get("qualified_name"),
                    "file": self._source_path(anchor), "start_line": anchor.get("start_line"),
                    "end_line": anchor.get("end_line"), "evidence_ids": [anchor_evidence.evidence_id]}]
        if related:
            node = related[0]
            primary.append({"fact_id": f"symbol:{node['id']}", "kind": "symbol", "symbol_id": node["id"],
                            "qualified_name": node.get("qualified_name"), "file": self._source_path(node),
                            "start_line": node.get("start_line"), "end_line": node.get("end_line"),
                            "evidence_ids": [self._node_evidence(node).evidence_id]})
        raw = self.get_raw_references(owner_symbol_id=anchor["id"])["data"]
        candidates = []
        for row in raw:
            if row.get("status") == "resolved":
                continue
            reference_id = row["id"]
            symbols = row.get("candidate_symbols") or []
            if symbols:
                for candidate in symbols:
                    candidates.append({"fact_id": f"candidate:{reference_id}:{candidate}", "kind": "candidate",
                                       "reference_id": reference_id, "symbol_id": candidate,
                                       "status": row.get("status"), "evidence_ids": [self._raw_reference_evidence(row).evidence_id]})
            else:
                candidates.append({"fact_id": f"unresolved:{reference_id}", "kind": "unresolved",
                                   "reference_id": reference_id, "status": row.get("status"),
                                   "evidence_ids": [self._raw_reference_evidence(row).evidence_id]})
        candidates = candidates[:6]
        spans = [self._task_context_span(anchor, anchor_evidence.evidence_id, commit)]
        spans.extend(self._task_context_span(node, self._node_evidence(node).evidence_id, commit)
                     for node in related[:3])
        value = {"version": "task-context-v0", "status": "available", "anchor": symbol,
                 "repository": repository, "base_commit": commit, "primary_targets": primary[:2],
                 "relations": relations, "candidates": candidates, "source_spans": [item for item in spans if item],
                 "expansion_handles": [{"symbol_id": item["symbol_id"], "command": "explain-symbol"}
                                       for item in primary], "truncation": {"truncated": False, "omitted": {},
                                       "max_serialized_chars": 6000}}
        return self._task_context_trim(value)

    def retrieve(self, task_text: str, *, identifiers: list[str] = (),
                 modes: tuple[str, ...] = ALL_MODES, limit: int = CANDIDATE_CAP,
                 ) -> dict:
        """PL-01 task-level hybrid retrieval (deterministic).

        Graph side (identifier/path modes) + local BM25 text side, fused
        under the frozen RRF k=60 contract.  The session keeps one
        ``TextIndex`` updated incrementally across calls; the reported index
        fingerprint/version pins the exact derived index a result was
        produced from.
        """
        _, commit = self._context()
        if getattr(self, "_text_index", None) is None:
            self._text_index = TextIndex()
        result = hybrid_retrieve(
            self, task_text, identifiers=list(identifiers), modes=modes,
            limit=limit, base_commit=commit, index=self._text_index)
        result["graph_generation"] = self.graph_generation
        return result

    def _budget_inputs(self, candidates: list[dict]) -> dict:
        """PL-03 wrapper inputs: graph root/inventory, definition flags, validity, snapshot."""
        repository = self.storage.repository()
        repository_row = dict(repository) if repository else {}
        root = str(repository_row.get("root_path") or "")
        _, commit = self._context()
        allowed = [str(row["path"]) for row in self.storage.rows(
            "SELECT path FROM files ORDER BY path")]
        flags: dict[str, bool] = {}
        validity: dict[str, bool] = {}
        for candidate in candidates:
            symbol_id = candidate.get("symbol_id")
            if not symbol_id or symbol_id in validity:
                continue
            row = self.storage.row(
                "SELECT metadata FROM nodes WHERE id=? LIMIT 1", (symbol_id,))
            validity[symbol_id] = row is not None
            if not row:
                continue
            metadata = row.get("metadata") or {}
            if isinstance(metadata, str):
                try:
                    metadata = json.loads(metadata)
                except (TypeError, ValueError):
                    metadata = {}
            if isinstance(metadata, dict) and "definition" in metadata:
                flags[symbol_id] = bool(metadata.get("definition"))
        return {"repo_root": root, "snapshot": commit, "allowed_files": allowed,
                "definition_flags": flags, "symbol_validity": validity}

    def assemble_context(self, candidates: list[dict],
                         budget_bytes: int = DEFAULT_CONTEXT_BUDGET,
                         primary_identities: tuple = (),
                         omitted_cursor: dict | None = None,
                         *, final_view=None, include_source: bool = True) -> dict:
        """PL-03 candidate-level context budget assembly (A1 amended contract).

        Enriches graph candidates with their definite declaration/definition
        flag from the graph (``definition`` metadata; a missing flag stays
        unknown - ``None`` - and is never inferred), restricts source reads to
        the graph ``files`` inventory, and binds the pagination digest to the
        graph snapshot (base commit).

        ``final_view`` / ``include_source`` are additive PL-02 composite
        parameters: ``final_view`` lets PL-03 budget the final externally
        shaped object (see ``context_budget.assemble_context``), and
        ``include_source=False`` skips source slicing/reading entirely
        (navigation-only assembly, ``slices_status="unavailable"``).
        """
        inputs = self._budget_inputs(candidates)
        return assemble_context(
            candidates, budget_bytes,
            repo_root=inputs["repo_root"] if include_source else "",
            definition_flags=inputs["definition_flags"],
            primary_identities=primary_identities,
            omitted_cursor=omitted_cursor, snapshot=inputs["snapshot"],
            allowed_files=inputs["allowed_files"] if include_source else None,
            symbol_validity=inputs["symbol_validity"],
            final_view=final_view)

    # -- PL-02 composite query (symbol + task dual mode) -------------------------

    @staticmethod
    def _definition_flag_value(metadata) -> bool | None:
        """Definite declaration/definition flag; a missing flag stays unknown."""
        if isinstance(metadata, dict) and "definition" in metadata:
            return bool(metadata.get("definition"))
        return None

    @staticmethod
    def _composite_entry(command: str, args: dict, reason: str) -> dict:
        return {"command": command, "args": args, "status": "available",
                "reason": reason}

    def _competing_symbols(self, resolution: list[dict]) -> list[dict]:
        """Same-name symbols still in competition after declaration pairing.

        A declaration row (``metadata.definition is False``) is paired with its
        definition and does not compete; every remaining symbol row competes
        when more than one is left.  Same order as ``definition_candidates``:
        ``(qualified_name, id)``.
        """
        if len(resolution) <= 1:
            return []
        symbols = [row for row in resolution if row.get("kind") in SYMBOL_KINDS]
        if len(symbols) <= 1:
            return []
        definitions = [row for row in symbols if self._definition_flag(row)]
        competing = definitions if definitions else symbols
        if len(competing) <= 1:
            return []
        return sorted(competing, key=lambda row: (row["qualified_name"], row["id"]))

    def composite_query(self, query: str, *, query_type: str, intent: str | None = None,
                        include_source: bool = True, include_callers: bool = False,
                        include_callees: bool = False, include_references: bool = False,
                        candidate_limit: int | None = None,
                        context_budget: int | None = None,
                        continuation: dict | None = None) -> dict:
        """PL-02 unified composite-query entry (explicit symbol or task mode).

        Both modes deliver through PL-03 (``assemble_context``): the final
        composite object is handed to PL-03 as its ``final_view``, so the byte
        budget, the ``serialized_bytes`` fixed point, the minimum legal
        response, omission markers and the pagination cursor are all computed
        on the delivered object itself (``budget.serialized_bytes`` equals the
        canonical byte count of the emitted payload; normal-path payloads stay
        within ``context_budget``).  Symbol mode feeds the resolved anchor
        symbol as the PL-03 primary candidate unit (source slices carry
        original-file UTF-8 byte coordinates); task mode feeds PL-01 retrieval
        candidates.  Composite never trims by itself.
        """
        if not isinstance(query, str):
            raise ValueError("query must be a string")
        if query_type not in COMPOSITE_QUERY_TYPES:
            raise ValueError(
                f"query_type is required and must be one of {COMPOSITE_QUERY_TYPES}")
        if intent is not None and intent not in COMPOSITE_INTENTS:
            raise ValueError(f"intent must be one of {COMPOSITE_INTENTS}")
        for name, value in (("include_source", include_source),
                            ("include_callers", include_callers),
                            ("include_callees", include_callees),
                            ("include_references", include_references)):
            if not isinstance(value, bool):
                raise ValueError(f"{name} must be a bool")
        if candidate_limit is None:
            limit = CANDIDATE_CAP
        elif (isinstance(candidate_limit, int) and not isinstance(candidate_limit, bool)
              and candidate_limit >= 1):
            limit = candidate_limit
        else:
            raise ValueError("candidate_limit must be a positive int")
        if continuation is not None and not isinstance(continuation, dict):
            raise ValueError("continuation must be an object")
        budget_value = DEFAULT_CONTEXT_BUDGET if context_budget is None else context_budget
        _validate_context_budget(budget_value)
        if query_type == "task":
            return self._composite_task(
                query, intent=intent, include_source=include_source, limit=limit,
                budget_value=budget_value, continuation=continuation)
        return self._composite_symbol(
            query, intent=intent, include_source=include_source,
            include_callers=include_callers, include_callees=include_callees,
            include_references=include_references, limit=limit,
            budget_value=budget_value, continuation=continuation)

    @staticmethod
    def _composite_truncation(envelope: dict,
                              relation_omitted: dict | None = None) -> dict:
        """Truncation report derived from the PL-03 envelope (passthrough)."""
        pl = envelope["truncation"]
        truncation = {
            "truncated": bool(pl.get("truncated")),
            "omitted_by_budget": pl.get("omitted_by_budget"),
            "next_offset": pl.get("next_offset"),
            "omitted_count": envelope["omitted_count"],
            "omitted_by_budget_count": envelope["omitted_by_budget_count"],
            "omitted_slice_count": envelope["omitted_slice_count"],
            "dedup_slice_count": envelope["dedup_slice_count"]}
        if relation_omitted is not None:
            # candidate_limit cap on the optional relation lists (not a budget
            # omission; kept separate from the PL-03 truncation fields).
            truncation["omitted_relations"] = dict(relation_omitted)
        return truncation

    @staticmethod
    def _relation_evidence_index(result: dict) -> dict[str, list[str]]:
        """Map neighbour node id -> sorted relation edge evidence ids."""
        index: dict[str, set] = {}
        for item in result.get("evidence") or []:
            if not isinstance(item, dict):
                continue
            evidence_id = item.get("evidence_id")
            if not evidence_id:
                continue
            for key in (item.get("source_id"), item.get("target_id")):
                if key:
                    index.setdefault(str(key), set()).add(str(evidence_id))
        return {key: sorted(value) for key, value in index.items()}

    def _relation_item(self, row: dict, evidence_index: dict) -> dict:
        """Compact one-hop relation item: identity, position, relation, evidence.

        Raw ``get_*`` rows carry internal repo/shard/file hashes and large
        metadata blobs; the composite delivers the agent-facing identity and
        keeps the edge evidence chain (module-external provenance stays
        reachable via the existing one-hop commands).
        """
        evidence_ids = evidence_index.get(str(row.get("id"))) or []
        if not evidence_ids:
            evidence_ids = [self._node_evidence(row).evidence_id]
        return {
            "symbol_id": row.get("id"), "name": row.get("name"),
            "qualified_name": row.get("qualified_name"), "kind": row.get("kind"),
            "language": row.get("language"), "file": self._source_path(row),
            "start_line": row.get("start_line"), "end_line": row.get("end_line"),
            "signature": row.get("signature"), "relation": row.get("relation"),
            "evidence_ids": list(evidence_ids)}

    @staticmethod
    def _merge_continuation_entries(base: list[dict], extra: list[dict]) -> list[dict]:
        """Append composite entries, skipping command+args duplicates."""
        merged = list(base)
        seen = {(entry.get("command"), tuple(sorted((entry.get("args") or {}).items())))
                for entry in merged if isinstance(entry, dict)}
        for entry in extra:
            key = (entry.get("command"), tuple(sorted((entry.get("args") or {}).items())))
            if key in seen:
                continue
            seen.add(key)
            merged.append(entry)
        return merged

    def _composite_symbol(self, query: str, *, intent, include_source, include_callers,
                          include_callees, include_references, limit,
                          budget_value, continuation) -> dict:
        definition, resolution = self._definition_core(query)
        anchor = definition["data"]
        if anchor is None:
            entries = [
                self._composite_entry("symbol", {"name": query}, "candidate_navigation"),
                self._composite_entry("retrieval", {"task_text": query, "mode": "all"},
                                      "candidate_navigation"),
                self._composite_entry("raw-references",
                                      {"raw_name": query, "match": "exact"},
                                      "candidate_navigation"),
            ]
            relation_omitted = {"callers": 0, "callees": 0, "references": 0}

            def view_not_found(envelope: dict) -> dict:
                return {
                    "schema": COMPOSITE_SCHEMA, "query": query, "query_type": "symbol",
                    "intent": intent,
                    "status": ("budget_insufficient"
                               if envelope["status"] == "budget_insufficient"
                               else "not_found"),
                    "budget_status": envelope["status"],
                    "source": {
                        "mode": "symbol",
                        "components": ["definition", "context-budget"],
                        "sections": {
                            "target": None, "definition_flags": None,
                            "source_spans": "context-budget", "candidates": "context-budget",
                            "ambiguous": "definition", "callers": None, "callees": None,
                            "references": None, "truncation": "context-budget",
                            "continuation": "composite-query"}},
                    "target": None, "definition_flags": [], "source_spans": [],
                    "candidates": [], "ambiguous": [], "callers": [], "callees": [],
                    "references": [], "caller_group": None,
                    "omitted_by_budget": envelope["omitted_by_budget"],
                    "truncation": self._composite_truncation(envelope, relation_omitted),
                    "continuation": {
                        "entries": entries,
                        "cursor": envelope["continuation"]["cursor"],
                        "next_record_minimum_bytes":
                            envelope["continuation"]["next_record_minimum_bytes"]},
                    "budget": envelope["budget"],
                    "serialized_bytes": envelope["serialized_bytes"],
                    "token_estimate": envelope["token_estimate"],
                }

            return self.assemble_context(
                [], budget_value, omitted_cursor=continuation,
                final_view=view_not_found, include_source=include_source)

        anchor_evidence = self._node_evidence(anchor)
        anchor_file = self._source_path(anchor)
        anchor_flag = self._definition_flag_value(anchor.get("metadata"))
        target = {
            "symbol_id": anchor["id"], "name": anchor.get("name"),
            "qualified_name": anchor.get("qualified_name"),
            "kind": anchor.get("kind"), "language": anchor.get("language"),
            "file": anchor_file, "start_line": anchor.get("start_line"),
            "end_line": anchor.get("end_line"), "signature": anchor.get("signature"),
            "definition_flag": anchor_flag,
            "evidence_ids": [anchor_evidence.evidence_id]}
        definition_flags = [{
            "symbol_id": anchor["id"], "name": anchor.get("name"),
            "qualified_name": anchor.get("qualified_name"), "kind": anchor.get("kind"),
            "file": anchor_file, "start_line": anchor.get("start_line"),
            "end_line": anchor.get("end_line"), "definition_flag": anchor_flag,
            "origin": "target", "source": "definition",
            "evidence_ids": [anchor_evidence.evidence_id]}]
        for declaration in definition.get("related_declarations") or []:
            definition_flags.append({
                "symbol_id": declaration["id"], "name": declaration.get("name"),
                "qualified_name": declaration.get("qualified_name"),
                "kind": declaration.get("kind"), "file": self._source_path(declaration),
                "start_line": declaration.get("start_line"),
                "end_line": declaration.get("end_line"),
                "definition_flag": self._definition_flag_value(declaration.get("metadata")),
                "origin": "related_declaration", "source": "definition",
                "evidence_ids": [self._node_evidence(declaration).evidence_id]})
        ambiguous = []
        for raw_row in self._competing_symbols(resolution):
            row = decode_row(raw_row)
            ambiguous.append({
                "symbol_id": row["id"], "name": row.get("name"), "kind": row.get("kind"),
                "qualified_name": row.get("qualified_name"), "file": self._source_path(row),
                "start_line": row.get("start_line"), "end_line": row.get("end_line"),
                "definition_flag": self._definition_flag_value(row.get("metadata")),
                "source": "definition", "status": "ambiguous",
                "evidence_ids": [self._node_evidence(row).evidence_id]})
        relation_lists: dict[str, list] = {}
        relation_omitted: dict[str, int] = {}
        relation_sources: dict[str, str | None] = {}
        components = ["definition", "context-budget"]
        caller_group = None
        fetches = (("callers", include_callers, self.get_callers),
                   ("callees", include_callees, self.get_callees),
                   ("references", include_references, self.get_references))
        for section, flag, fetch in fetches:
            result = fetch(anchor["id"]) if flag else None
            data = result["data"] if flag else []
            evidence_index = self._relation_evidence_index(result) if flag else {}
            relation_lists[section] = [self._relation_item(row, evidence_index)
                                       for row in data[:limit]]
            relation_omitted[section] = max(len(data) - limit, 0) if flag else 0
            relation_sources[section] = section if flag else None
            if flag:
                components.append(section)
            if section == "callers" and flag:
                caller_group = result.get("caller_group")
        extra_entries = [
            self._composite_entry("task-context", {"symbol": anchor["id"]},
                                  "full_task_context"),
            self._composite_entry("explain-symbol", {"anchor": anchor["id"]},
                                  "evidence_bundle"),
        ]
        if not include_callers:
            extra_entries.append(self._composite_entry("callers", {"symbol": anchor["id"]},
                                                       "on_demand_callers"))
        if not include_callees:
            extra_entries.append(self._composite_entry("callees", {"symbol": anchor["id"]},
                                                       "on_demand_callees"))
        if not include_references:
            extra_entries.append(self._composite_entry("references", {"symbol": anchor["id"]},
                                                       "on_demand_references"))
        semantic_status = "ambiguous" if ambiguous else "available"
        anchor_candidate = {
            "name": anchor.get("name"), "kind": anchor.get("kind"),
            "file": anchor_file, "start_line": anchor.get("start_line"),
            "end_line": anchor.get("end_line"), "symbol_id": anchor["id"],
            "source": "graph", "rank": 1, "entry_source": ["symbol"]}
        source_section = {
            "mode": "symbol", "components": components,
            "sections": {
                "target": "definition", "definition_flags": "definition",
                "source_spans": "context-budget", "candidates": "context-budget",
                "ambiguous": "definition", **relation_sources,
                "truncation": "context-budget", "continuation": "composite-query"}}

        def view_symbol(envelope: dict) -> dict:
            slices = envelope["slices"]
            source_spans = [{"slice_id": slice_id, **slices[slice_id]}
                            for slice_id in sorted(slices)]
            entries = self._merge_continuation_entries(
                envelope["continuation"]["entries"], extra_entries)
            return {
                "schema": COMPOSITE_SCHEMA, "query": query, "query_type": "symbol",
                "intent": intent,
                "status": ("budget_insufficient"
                           if envelope["status"] == "budget_insufficient"
                           else semantic_status),
                "budget_status": envelope["status"],
                "source": source_section,
                "target": target, "definition_flags": definition_flags,
                "source_spans": source_spans, "candidates": envelope["units"],
                "ambiguous": ambiguous,
                "callers": relation_lists["callers"],
                "callees": relation_lists["callees"],
                "references": relation_lists["references"],
                "caller_group": caller_group,
                "omitted_by_budget": envelope["omitted_by_budget"],
                "truncation": self._composite_truncation(envelope, relation_omitted),
                "continuation": {
                    "entries": entries,
                    "cursor": envelope["continuation"]["cursor"],
                    "next_record_minimum_bytes":
                        envelope["continuation"]["next_record_minimum_bytes"]},
                "budget": envelope["budget"],
                "serialized_bytes": envelope["serialized_bytes"],
                "token_estimate": envelope["token_estimate"]}

        return self.assemble_context(
            [anchor_candidate], budget_value, primary_identities=(anchor["id"],),
            omitted_cursor=continuation, final_view=view_symbol,
            include_source=include_source)

    def _composite_task(self, query: str, *, intent, include_source, limit,
                        budget_value, continuation) -> dict:
        retrieval = self.retrieve(query, limit=limit)
        candidates_in = retrieval["candidates"]
        status = {"available": "available", "ambiguous": "ambiguous",
                  "empty": "empty"}[retrieval["status"]]
        ambiguity = retrieval.get("ambiguity") or []
        ambiguous, ambiguous_names = _merge_task_ambiguity(
            ambiguity, retrieval.get("candidates") or [])
        source_section = {
            "mode": "task", "components": ["retrieval", "context-budget"],
            "sections": {
                "target": None, "definition_flags": "context-budget",
                "source_spans": "context-budget", "candidates": "retrieval+context-budget",
                "ambiguous": "retrieval", "callers": None, "callees": None,
                "references": None, "truncation": "context-budget",
                "continuation": "composite-query"}}

        def view_task(envelope: dict) -> dict:
            units = envelope["units"]
            slices = envelope["slices"]
            spans = [{"slice_id": slice_id, **slices[slice_id]}
                     for slice_id in sorted(slices)]
            definition_flags = []
            for unit in units:
                nav = unit["nav"]
                definition_flags.append({
                    "symbol_id": nav.get("symbol_id"), "name": nav.get("name"),
                    "kind": nav.get("kind"), "file": nav.get("file"),
                    "start_line": nav.get("start_line"), "end_line": nav.get("end_line"),
                    "definition_flag": nav.get("definition_flag"),
                    "source": "context-budget"})
            entries = [*envelope["continuation"]["entries"]]
            if status == "available" and units:
                top = next((unit["nav"] for unit in units
                            if unit["nav"].get("symbol_id")), None)
                if top is not None:
                    entries.extend([
                        self._composite_entry("task-context", {"symbol": top["symbol_id"]},
                                              "primary_candidate_context"),
                        self._composite_entry("explain-symbol", {"anchor": top["symbol_id"]},
                                              "primary_candidate_evidence")])
            elif status == "ambiguous":
                for name in ambiguous_names[:limit]:
                    entries.append(self._composite_entry(
                        "definition", {"symbol": name}, "ambiguous_candidate_navigation"))
            elif status == "empty":
                entries.extend([
                    self._composite_entry("symbol", {"name": query}, "candidate_navigation"),
                    self._composite_entry("raw-references",
                                          {"raw_name": query, "match": "substring", "limit": 20},
                                          "candidate_navigation"),
                    self._composite_entry("retrieval",
                                          {"task_text": query, "mode": "text"},
                                          "candidate_navigation")])
            return {
                "schema": COMPOSITE_SCHEMA, "query": query, "query_type": "task",
                "intent": intent,
                "status": ("budget_insufficient"
                           if envelope["status"] == "budget_insufficient"
                           else status),
                "budget_status": envelope["status"],
                "source": source_section,
                "target": None, "definition_flags": definition_flags,
                "source_spans": spans, "candidates": units, "ambiguous": ambiguous,
                "callers": [], "callees": [], "references": [], "caller_group": None,
                "omitted_by_budget": envelope["omitted_by_budget"],
                "truncation": self._composite_truncation(envelope),
                "continuation": {
                    "entries": entries,
                    "cursor": envelope["continuation"]["cursor"],
                    "next_record_minimum_bytes":
                        envelope["continuation"]["next_record_minimum_bytes"]},
                "budget": envelope["budget"],
                "serialized_bytes": envelope["serialized_bytes"],
                "token_estimate": envelope["token_estimate"]}

        return self.assemble_context(
            candidates_in, budget_value, omitted_cursor=continuation,
            final_view=view_task, include_source=include_source)

    def explain_symbol(self, symbol: str, *, max_evidence: int = 20, max_symbols: int = 8,
                       max_edges: int = 12, max_sections: int = 6,
                       max_primary: int | None = None, max_supporting: int | None = None,
                       max_total: int | None = None, bundle_profile: str = "generic",
                       focus_terms: tuple[str, ...] = (), analysis=None) -> dict:
        started = time.perf_counter()
        budget = self._budget(max_evidence, max_symbols, max_edges, max_sections,
                              max_primary, max_supporting, max_total)
        definition = self.get_definition(symbol)
        anchor = definition["data"]
        if not anchor:
            bundle = EvidenceBundle.create(
                anchor=symbol, intent="explain_symbol", summary=f"Symbol not found: {symbol}",
                primary_evidence=[], supporting_evidence=[], related_entities=[],
                uncertainties=["unresolved symbol anchor"], generation=self.graph_generation,
                budget=budget, profile=bundle_profile, focus_terms=focus_terms,
            )
            result = self._bundle_result(bundle, started)
            features = _parse_analysis_request(analysis)
            if features:
                result["analysis"] = {
                    feature: {"status": "not_available", "reason": "symbol_not_found",
                              "coverage": {"type": "none"}}
                    for feature in features
                }
            return result
        callers, callees = self.get_callers(anchor["id"]), self.get_callees(anchor["id"])
        references = self.get_references(anchor["id"])
        documents = self._cross_layer_neighbors(anchor["id"], CROSS_RELATIONS, True)
        relation_evidence = (self._evidence_from(callers) + self._evidence_from(callees)
                             + self._evidence_from(references))[:budget.max_edges]
        document_nodes = documents["data"][:budget.max_sections]
        document_node_evidence = list({
            item.evidence_id: item for item in (
                self._node_evidence(document) for document in document_nodes
            )
        }.values())
        document_link_evidence = self._evidence_from(documents)[:budget.max_sections]
        shard_evidence: list[Evidence] = []
        if anchor.get("shard_id"):
            repository, commit = self._context()
            shard = self._shard(anchor["shard_id"])
            shard_evidence.append(Evidence.create(
                kind="SHARD_RELATION", source_id=anchor["id"], relation="MEMBER_OF",
                target_id=anchor["shard_id"], repository=repository, commit=commit,
                generation=self.graph_generation, provenance="directory_shard",
                confidence=1.0, source_path=self._source_path(anchor),
                start_line=anchor.get("start_line"), end_line=anchor.get("end_line"),
                summary=f"{anchor['qualified_name']} belongs to {(shard or {}).get('path', anchor['shard_id'])}",
                fact_id=f"{anchor['id']}:{anchor['shard_id']}",
                metadata={"direct": True, "boundary_relevant": False},
            ))
        related = [anchor, *callers["data"], *callees["data"], *documents["data"]]
        bundle = EvidenceBundle.create(
            anchor=symbol, intent="explain_symbol",
            summary=(f"{anchor['kind']} {anchor['qualified_name']}"
                     + (f" {anchor['signature']}" if anchor.get("signature") else "")),
            primary_evidence=[*self._evidence_from(definition), *document_node_evidence],
            supporting_evidence=[*relation_evidence, *shard_evidence, *document_link_evidence],
            related_entities=related, uncertainties=[], generation=self.graph_generation,
            budget=budget, profile=bundle_profile, focus_terms=focus_terms,
        )
        result = self._bundle_result(bundle, started)
        result["call_semantics"] = self.get_call_semantics(anchor["id"])["data"]
        features = _parse_analysis_request(analysis)
        if features:
            result["analysis"] = self._analysis_sections(anchor["id"], features)
        return result

    def _resolve_document(self, document: str) -> dict | None:
        value = document.casefold()
        candidates = []
        for raw in self.view.all("Node"):
            row = decode_row(raw)
            if row.get("kind") not in {"Document", "DocumentSection", "Requirement",
                                       "Spec", "ShardDocument"}:
                continue
            metadata = row.get("metadata") or {}
            fields = [row.get("id", ""), row.get("qualified_name", ""), row.get("name", ""),
                      metadata.get("path", ""), metadata.get("heading_path", "")]
            exact = any(str(field).casefold() == value for field in fields)
            contains = any(value in str(field).casefold() for field in fields if field)
            if exact or contains:
                candidates.append((0 if exact else 1, row.get("qualified_name", ""), row["id"], row))
        return min(candidates)[-1] if candidates else None

    def find_related_code(self, document: str, *, max_evidence: int = 20,
                          max_symbols: int = 8, max_edges: int = 12,
                          max_sections: int = 6, bundle_profile: str = "generic",
                          focus_terms: tuple[str, ...] = (), max_primary: int | None = None,
                          max_supporting: int | None = None, max_total: int | None = None,
                          analysis=None, analysis_symbol_id: str | None = None) -> dict:
        started = time.perf_counter()
        budget = self._budget(max_evidence, max_symbols, max_edges, max_sections,
                              max_primary, max_supporting, max_total)
        source = self._resolve_document(document)
        if not source:
            bundle = EvidenceBundle.create(
                anchor=document, intent="find_related_code", summary=f"Document not found: {document}",
                primary_evidence=[], supporting_evidence=[], related_entities=[],
                uncertainties=["unresolved document or section anchor"],
                generation=self.graph_generation, budget=budget,
                profile=bundle_profile, focus_terms=focus_terms,
            )
            return self._bundle_result(bundle, started)
        relations = sorted(CROSS_RELATIONS)
        placeholders = ",".join("?" for _ in relations)
        edges = self.view.query(
            "Edge", f"SELECT * FROM edges WHERE src_id=? AND type IN ({placeholders})",
            (source["id"], *relations),
            lambda row: row.get("src_id") == source["id"] and row.get("type") in CROSS_RELATIONS,
        )
        target_rows = self.view.by_ids("Node", [edge["dst_id"] for edge in edges])
        targets = {row["id"]: decode_row(row) for row in target_rows}
        node_map = {source["id"]: source, **targets}
        resolved = [self._edge_evidence(decode_row(edge), node_map) for edge in edges]
        raw_rows = self.view.query(
            "RawEvidenceLink", "SELECT * FROM raw_evidence_links WHERE source_node_id=?",
            (source["id"],), lambda row: row.get("source_node_id") == source["id"],
        )
        raw = [self._raw_link_evidence(decode_row(row)) for row in raw_rows]
        candidates = [item for item in raw if item.metadata.get("resolution_status") != "resolved"]
        primary = [self._node_evidence(source)]
        primary += resolved[:budget.max_edges]
        related = sorted(targets.values(), key=lambda row: (row.get("qualified_name", ""), row["id"]))
        shards = sorted({item.get("shard_id") for item in related if item.get("shard_id")})
        uncertainties = [f"{len(candidates)} ambiguous or unresolved candidate links"] if candidates else []
        if not resolved:
            uncertainties.append("no resolved code evidence")
        bundle = EvidenceBundle.create(
            anchor=document, intent="find_related_code",
            summary=f"Resolved code for {source.get('qualified_name')}: {len(resolved)} links; shards={shards}",
            primary_evidence=primary, supporting_evidence=candidates,
            related_entities=related, uncertainties=uncertainties,
            generation=self.graph_generation, budget=budget,
            profile=bundle_profile, focus_terms=focus_terms,
        )
        result = self._bundle_result(bundle, started)
        features = _parse_analysis_request(analysis)
        if not features:
            return result
        selectable = {
            item["id"]: item for item in result["bundle"]["related_entities"]
            if item.get("kind") in SYMBOL_KINDS
        }
        if not selectable:
            result["analysis"] = self._analysis_v1_error(
                features, "ANALYSIS_NO_SELECTABLE_SYMBOL",
                "analysis requires a code symbol returned by this evidence bundle",
            )
        elif analysis_symbol_id is None:
            result["analysis"] = self._analysis_v1_error(
                features, "ANALYSIS_SYMBOL_ID_REQUIRED",
                "analysis-symbol-id must select one returned code symbol",
            )
        elif analysis_symbol_id not in selectable:
            result["analysis"] = self._analysis_v1_error(
                features, "ANALYSIS_SYMBOL_ID_NOT_RETURNED",
                "analysis-symbol-id is not a code symbol returned by this evidence bundle",
            )
        else:
            result["analysis"] = self._analysis_v1(selectable[analysis_symbol_id], features)
        return result

    def find_related_documents(self, symbol: str, *, max_evidence: int = 20,
                               max_symbols: int = 8, max_edges: int = 12,
                               max_sections: int = 6, bundle_profile: str = "generic",
                               focus_terms: tuple[str, ...] = (), max_primary: int | None = None,
                               max_supporting: int | None = None, max_total: int | None = None,
                               analysis=None) -> dict:
        started = time.perf_counter()
        budget = self._budget(max_evidence, max_symbols, max_edges, max_sections,
                              max_primary, max_supporting, max_total)
        anchor = self._resolve(symbol)
        if not anchor:
            bundle = EvidenceBundle.create(
                anchor=symbol, intent="find_related_documents", summary=f"Symbol not found: {symbol}",
                primary_evidence=[], supporting_evidence=[], related_entities=[],
                uncertainties=["unresolved symbol anchor"], generation=self.graph_generation,
                budget=budget, profile=bundle_profile, focus_terms=focus_terms,
            )
            return self._bundle_result(bundle, started)
        anchor = decode_row(anchor)
        relations = sorted(CROSS_RELATIONS)
        placeholders = ",".join("?" for _ in relations)
        edges = self.view.query(
            "Edge", f"SELECT * FROM edges WHERE dst_id=? AND type IN ({placeholders})",
            (anchor["id"], *relations),
            lambda row: row.get("dst_id") == anchor["id"] and row.get("type") in CROSS_RELATIONS,
        )
        sources = {row["id"]: decode_row(row) for row in self.view.by_ids(
            "Node", [edge["src_id"] for edge in edges])}
        node_map = {anchor["id"]: anchor, **sources}
        link_evidence = [self._edge_evidence(decode_row(edge), node_map) for edge in edges]
        documents = sorted(sources.values(),
                           key=lambda row: (row.get("qualified_name", ""), row["id"]))[:budget.max_sections]
        primary = [self._node_evidence(item) for item in documents]
        uncertainties = [] if documents else ["no resolved document evidence"]
        bundle = EvidenceBundle.create(
            anchor=symbol, intent="find_related_documents",
            summary=f"Related document sections for {anchor['qualified_name']}: {len(documents)}",
            primary_evidence=primary, supporting_evidence=link_evidence[:budget.max_edges],
            related_entities=documents, uncertainties=uncertainties,
            generation=self.graph_generation, budget=budget,
            profile=bundle_profile, focus_terms=focus_terms,
        )
        result = self._bundle_result(bundle, started)
        features = _parse_analysis_request(analysis)
        if features:
            result["analysis"] = self._analysis_v1(anchor, features)
        return result

    def explain_module(self, module: str, *, max_evidence: int = 20,
                       max_symbols: int = 8, max_edges: int = 12,
                       max_sections: int = 6, bundle_profile: str = "generic",
                       focus_terms: tuple[str, ...] = (), max_primary: int | None = None,
                       max_supporting: int | None = None, max_total: int | None = None) -> dict:
        started = time.perf_counter()
        budget = self._budget(max_evidence, max_symbols, max_edges, max_sections,
                              max_primary, max_supporting, max_total)
        shard = self._shard(module)
        if not shard:
            node = self._resolve(module)
            shard = self._shard(node["shard_id"]) if node and node.get("shard_id") else None
        if not shard:
            bundle = EvidenceBundle.create(
                anchor=module, intent="explain_module", summary=f"Module not found: {module}",
                primary_evidence=[], supporting_evidence=[], related_entities=[],
                uncertainties=["unresolved shard or symbol anchor"], generation=self.graph_generation,
                budget=budget, profile=bundle_profile, focus_terms=focus_terms,
            )
            return self._bundle_result(bundle, started)
        rows = self.view.query(
            "Node", "SELECT * FROM nodes WHERE shard_id=?", (shard["shard_id"],),
            lambda row: row.get("shard_id") == shard["shard_id"],
        )
        nodes = [decode_row(row) for row in rows if row.get("kind") in SYMBOL_KINDS]
        public = set(shard.get("public_symbols") or [])
        nodes.sort(key=lambda row: (0 if row["id"] in public else 1,
                                   row.get("qualified_name", ""), row["id"]))
        primary_nodes = nodes[:budget.max_symbols]
        dependencies = self.get_dependencies(shard["shard_id"])
        dependents = self.get_dependents(shard["shard_id"])
        boundary = (self._evidence_from(dependencies) + self._evidence_from(dependents))[:budget.max_edges]
        node_ids = {node["id"] for node in nodes}
        documents: list[dict] = []
        document_links: list[Evidence] = []
        if node_ids:
            node_placeholders = ",".join("?" for _ in node_ids)
            relations = sorted(CROSS_RELATIONS)
            relation_placeholders = ",".join("?" for _ in relations)
            edges = self.view.query(
                "Edge", f"SELECT * FROM edges WHERE dst_id IN ({node_placeholders}) "
                f"AND type IN ({relation_placeholders})",
                (*sorted(node_ids), *relations),
                lambda row: row.get("dst_id") in node_ids and row.get("type") in CROSS_RELATIONS,
            )
            source_rows = self.view.by_ids("Node", [edge["src_id"] for edge in edges])
            sources = {row["id"]: decode_row(row) for row in source_rows}
            node_map = {node["id"]: node for node in nodes} | sources
            document_links = [self._edge_evidence(decode_row(edge), node_map) for edge in edges]
            documents = sorted(sources.values(), key=lambda row: (row["qualified_name"], row["id"]))[:budget.max_sections]
        bundle = EvidenceBundle.create(
            anchor=module, intent="explain_module",
            summary=(f"Shard {shard['path']}: {len(nodes)} symbols, "
                     f"{len(dependencies['data'])} outbound and {len(dependents['data'])} inbound dependencies"),
            primary_evidence=[self._node_evidence(node) for node in primary_nodes],
            supporting_evidence=[*boundary, *document_links[:budget.max_sections]],
            related_entities=[*primary_nodes, *dependencies["data"], *dependents["data"], *documents],
            uncertainties=[], generation=self.graph_generation, budget=budget,
            profile=bundle_profile, focus_terms=focus_terms,
        )
        return self._bundle_result(bundle, started)

    def trace_evidence(self, requested_id: str, *, max_evidence: int = 1,
                       max_symbols: int = 4, max_edges: int = 4,
                       max_sections: int = 2) -> dict:
        started = time.perf_counter()
        budget = self._budget(max_evidence, max_symbols, max_edges, max_sections)
        found: Evidence | None = None
        related: list[dict] = []
        repository, commit = self._context()
        if requested_id.startswith(("E-CODE-", "E-DOC-")):
            for raw in self.view.all("Node"):
                node = decode_row(raw)
                is_document = node.get("kind") in {
                    "Document", "DocumentSection", "Requirement", "Spec", "ShardDocument",
                }
                kind = "DOCUMENT_SECTION" if is_document else "CODE_DEFINITION"
                relation = "DOCUMENTS" if is_document else "DEFINES"
                candidate = evidence_id(
                    kind, repository, str(node.get("file_id") or node["id"]), relation,
                    node["id"], node["id"],
                )
                if candidate == requested_id:
                    item = self._node_evidence(node)
                    found, related = item, [node]; break
        elif requested_id.startswith(("E-CALL-", "E-DEP-", "E-XLINK-")):
            for raw in self.view.all("Edge"):
                edge = decode_row(raw)
                relation = edge["type"]
                kind = ("CALL_RELATION" if relation == "CALLS" else
                        "REFERENCE" if relation == "REFERENCES" else
                        "CROSS_LAYER_LINK" if relation in CROSS_RELATIONS else "DEPENDENCY")
                candidate = evidence_id(
                    kind, repository, edge["src_id"], relation, edge["dst_id"], edge["id"],
                )
                if candidate == requested_id:
                    nodes = {row["id"]: decode_row(row) for row in self.view.by_ids(
                        "Node", (edge["src_id"], edge["dst_id"]))}
                    item = self._edge_evidence(edge, nodes)
                    found = item; related = [nodes.get(edge["src_id"], {}), nodes.get(edge["dst_id"], {})]; break
            if found is None and requested_id.startswith("E-XLINK-"):
                for raw in self.view.all("RawEvidenceLink"):
                    row = decode_row(raw)
                    targets = row.get("candidate_targets") or []
                    target = (row.get("resolved_target_id") or next(
                        iter(targets), f"raw:{row.get('raw_anchor', '')}"))
                    relation = ("CANDIDATE" if row.get("resolution_status") != "resolved"
                                else "DOCUMENTS")
                    candidate = evidence_id(
                        "CROSS_LAYER_LINK", repository, row["source_node_id"], relation,
                        target, row["id"],
                    )
                    if candidate == requested_id:
                        item = self._raw_link_evidence(row)
                        found, related = item, [row]; break
        elif requested_id.startswith("E-REF-"):
            for raw in self.view.all("RawReference"):
                row = decode_row(raw)
                target = (row.get("resolved_symbol_id") or next(
                    iter(row.get("candidate_symbols") or []), f"raw:{row.get('raw_name', '')}"))
                relation = row.get("reference_type") or "REFERENCES"
                candidate = evidence_id(
                    "REFERENCE", repository, row["owner_symbol_id"], relation, target, row["id"],
                )
                if candidate == requested_id:
                    item = self._raw_reference_evidence(row)
                    found, related = item, [row]; break
        elif requested_id.startswith("E-SHARD-"):
            shards = {row["shard_id"]: decode_row(row) for row in self.view.all("Shard")}
            for edge in self.view.all("BoundaryEdge"):
                candidate = evidence_id(
                    "SHARD_RELATION", repository, edge["src_shard_id"], edge["edge_type"],
                    edge["dst_shard_id"], edge["edge_id"],
                )
                if candidate == requested_id:
                    item = self._shard_edge_evidence(
                        edge, (shards.get(edge["src_shard_id"]) or {}).get("path"))
                    found = item
                    related = [shards.get(edge["src_shard_id"], {}),
                               shards.get(edge["dst_shard_id"], {})]
                    break
            if found is None:
                for raw in self.view.all("Node"):
                    node = decode_row(raw)
                    if not node.get("shard_id"):
                        continue
                    shard = shards.get(node["shard_id"])
                    fact_id = f"{node['id']}:{node['shard_id']}"
                    candidate = evidence_id(
                        "SHARD_RELATION", repository, node["id"], "MEMBER_OF",
                        node["shard_id"], fact_id,
                    )
                    if candidate != requested_id:
                        continue
                    item = Evidence.create(
                        kind="SHARD_RELATION", source_id=node["id"], relation="MEMBER_OF",
                        target_id=node["shard_id"], repository=repository, commit=commit,
                        generation=self.graph_generation, provenance="directory_shard",
                        confidence=1.0, source_path=self._source_path(node),
                        start_line=node.get("start_line"), end_line=node.get("end_line"),
                        summary=f"{node['qualified_name']} belongs to {(shard or {}).get('path', node['shard_id'])}",
                        fact_id=fact_id,
                        metadata={"direct": True, "boundary_relevant": False},
                    )
                    found, related = item, [node, shard or {}]
                    break
        bundle = EvidenceBundle.create(
            anchor=requested_id, intent="trace_evidence",
            summary=(f"Evidence trace for {requested_id}" if found else f"Evidence not found: {requested_id}"),
            primary_evidence=[found] if found else [], supporting_evidence=[],
            related_entities=related, uncertainties=[] if found else ["unknown evidence ID"],
            generation=self.graph_generation, budget=budget,
        )
        return self._bundle_result(bundle, started)

    def get_execution(
        self, *, include_execution: bool = False, file: str | None = None,
        path_prefix: str | None = None, line: int | None = None,
        status: str | None = None, site: str | None = None,
        limit: int | None = None, offset: int = 0,
    ) -> dict:
        """Read-only execution-extension view (opt-in, default disabled)."""
        from .execution_query import query_execution

        return query_execution(
            self.storage.path, enabled=include_execution, file=file,
            path_prefix=path_prefix, line=line, status=status, site=site,
            limit=limit, offset=offset)

    def status(self) -> dict:
        started = time.perf_counter()
        repository = self.storage.repository()
        counts = {"files": self.storage.row("SELECT COUNT(*) AS count FROM files")["count"],
                  "shards": len(self.view.all("Shard")), "nodes": len(self.view.all("Node")),
                  "edges": len(self.view.all("Edge")),
                  "raw_references": len(self.view.all("RawReference")),
                  "raw_evidence_links": len(self.view.all("RawEvidenceLink"))}
        latest = self.storage.row("SELECT * FROM graph_generation ORDER BY generation DESC LIMIT 1")
        return self._result({"repository": decode_row(repository) if repository else None,
                             "counts": counts,
                             "latest_generation": decode_row(latest) if latest else None,
                             "database_size": self.storage.database_size,
                             "overlay_size": sum(item.database_size for item in self.view.layers),
                             "freshness": self.freshness}, started)
