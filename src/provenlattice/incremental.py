from __future__ import annotations

import json
import time
from pathlib import Path

from .graph import PARSER_FACTS_VERSION, build_graph, parsed_from_dict
from .identity import path_id, repository_id, symbol_id
from .impact import compute_impact_frontier
from .models import Delta, Metrics, ParsedFile
from .parser import parse_file_with_diagnostics
from .resolver import CALL_KIND_VERSION
from .scanner import scan_repository
from .shard import ShardStrategy
from .storage import SQLiteStorage


def _quick_index_ok(storage: SQLiteStorage, old_states: dict[str, dict],
                    old_fingerprints: dict[str, str]) -> bool:
    """Cheap integrity gate for the no-change fast path.

    ``file_state`` and ``shards`` are the small tables that must agree with the
    whole graph before an unchanged update may skip loading nodes/edges. A
    mismatch falls back to the normal rebuild/error path instead of silently
    returning a false "unchanged" answer.
    """
    files = storage.row("SELECT COUNT(*) AS count FROM files")
    shards = storage.row("SELECT COUNT(*) AS count FROM shards")
    return bool(
        files and shards
        and int(files["count"]) == len(old_states)
        and int(shards["count"]) == len(old_fingerprints)
    )


def _file_node_metadata_changed(old: dict, new) -> bool:
    """Fast File-node comparison that never serialises ``new.metadata``.

    File metadata carries the full parsed file under ``parsed``. The source
    hash and the parser identity are the equivalence condition: if the bytes
    and parser are unchanged, the deterministic parse cannot differ. If either
    signal is absent, callers fall back to the original full comparison.
    """
    try:
        old_meta = json.loads(old["metadata"])
    except (TypeError, ValueError):
        return True
    new_meta = new.metadata or {}
    old_parsed = old_meta.get("parsed") or {}
    new_parsed = new_meta.get("parsed") or {}
    old_parser = old_parsed.get("parser")
    new_parser = new_parsed.get("parser")
    if not old_parser or not new_parser:
        return old["metadata"] != json.dumps(new.metadata, sort_keys=True)
    return (
        old_meta.get("relative_path") != new_meta.get("relative_path")
        or old_meta.get("shard_path") != new_meta.get("shard_path")
        or old_parser != new_parser
    )


def _node_changed(old: dict, new) -> bool:
    if (
        old["source_hash"], old["start_line"], old["end_line"]
    ) != (new.source_hash, new.start_line, new.end_line):
        return True
    if new.kind == "File":
        return _file_node_metadata_changed(old, new)
    return old["metadata"] != json.dumps(new.metadata, sort_keys=True)


def _parser_facts_current(storage: SQLiteStorage, repo_id: str) -> bool:
    """Whether every File node carries the current extractor + resolver facts.

    One aggregate scan, not ``parser_cache``: the no-change fast path must stay
    one small read, yet an old cache must not be reused just because the source
    hashes match. Both versions are checked because a resolver-only change can
    leave stale raw-reference rows even when the parser facts are unchanged.
    """
    row = storage.row(
        "SELECT COUNT(*) AS total, "
        "SUM(json_extract(metadata, '$.parsed.parser_facts_version')=?) "
        "AS parser_current, "
        "SUM(json_extract(metadata, '$.parsed.call_kind_version')=?) "
        "AS call_current "
        "FROM nodes WHERE repo_id=? AND kind='File'",
        (PARSER_FACTS_VERSION, CALL_KIND_VERSION, repo_id),
    )
    total = int(row["total"] or 0)
    return (
        total == int(row["parser_current"] or 0)
        == int(row["call_current"] or 0)
    )


def incremental_update(
    repo: str | Path, database: str | Path | None = None, *, strategy: ShardStrategy | None = None,
    repository_id_override: str | None = None,
) -> dict:
    started = time.perf_counter()
    root = Path(repo).resolve()
    database = Path(database).resolve() if database else root / ".provenlattice" / "codegraph.db"
    repo_id = repository_id_override or repository_id(root)
    sources = scan_repository(root)
    source_by_path = {source.relative_path: source for source in sources}
    with SQLiteStorage(database) as storage:
        generation = storage.current_generation(repo_id)
        if generation == 0:
            raise RuntimeError("repository is not indexed; run `provenlattice index` first")
        old_states = storage.file_states(repo_id)
        old_fingerprints = storage.shard_fingerprints()
        parser_facts_ok = _parser_facts_current(storage, repo_id)

        current_paths = set(source_by_path)
        old_paths = set(old_states)
        added = current_paths - old_paths
        deleted = old_paths - current_paths
        modified = {
            path for path in current_paths & old_paths
            if source_by_path[path].source_hash != old_states[path]["source_hash"]
        }
        changed = added | modified | deleted
        if not changed and parser_facts_ok:
            if not _quick_index_ok(storage, old_states, old_fingerprints):
                raise RuntimeError(
                    "index integrity check failed (files/shards/file_state mismatch); "
                    "run `provenlattice index` to rebuild"
                )
            return {
                "repo_id": repo_id,
                "graph_generation": generation,
                "changed": False,
                "delta": Delta().to_dict(),
                "metrics": Metrics(
                    files_scanned=len(sources), files_reused=len(sources),
                    shards_reused=len(old_fingerprints),
                    database_size=storage.database_size,
                ).to_dict(),
            }

        old_cache = storage.parser_cache(repo_id)
        stale_parser: set[str] = set()
        if not parser_facts_ok:
            # Extractor semantics changed: cached parser facts (including the
            # old last-wins static-import target_module) must be re-parsed even
            # when the source hash is unchanged.
            stale_parser = {
                path for path in current_paths & old_paths
                if (
                    (old_cache.get(path) or {}).get("parser_facts_version")
                    != PARSER_FACTS_VERSION
                    or (old_cache.get(path) or {}).get("call_kind_version")
                    != CALL_KIND_VERSION
                )
            }
            changed |= stale_parser
        # TI-05 (W1) O1: keep only id sets + boundary edges in memory; full rows
        # are fetched on demand for the affected subsets below. Delta values
        # must stay byte-equivalent to the previous full-row snapshots.
        old_node_ids = storage.snapshot_id_sets("nodes")
        old_edge_ids = storage.snapshot_id_sets("edges")
        old_boundary_edges = storage.boundary_edges()
        old_references = storage.raw_reference_cache(repo_id)

        reparsed = added | modified | stale_parser
        parsed_files = {}
        parse_failures = 0
        syntax_error_files = 0
        for path, source in source_by_path.items():
            if path in reparsed:
                try:
                    parsed_files[path], has_error = parse_file_with_diagnostics(
                        source.path, path, source.language
                    )
                except Exception as error:
                    parsed_files[path] = ParsedFile(
                        [], [], [], parser=f"failed:{type(error).__name__}"
                    )
                    has_error = False
                    parse_failures += 1
                syntax_error_files += int(has_error)
            else:
                cached = old_cache.get(path)
                if cached is None:
                    raise RuntimeError(f"missing parser cache for unchanged file: {path}")
                parsed_files[path] = parsed_from_dict(cached)

        changed_file_ids = {path_id(repo_id, "File", path) for path in changed}
        # TI-05 O1: old symbol facts only need rows of changed files.
        old_symbol_facts = {
            node_id: (row["name"], row["qualified_name"])
            for row in storage.rows_by_file_ids("nodes", changed_file_ids)
            if (node_id := row["id"])
            and row["kind"] in {"File", "Namespace", "Class", "Struct", "Interface", "Function", "Method", "Type"}
        }
        new_symbol_facts: dict[str, tuple[str, str]] = {}
        for path in reparsed:
            file_id = path_id(repo_id, "File", path)
            module_parts = list(Path(path).with_suffix("").parts)
            if module_parts and module_parts[-1] == "__init__":
                module_parts.pop()
            module = ".".join(module_parts)
            new_symbol_facts[file_id] = (Path(path).name, module)
            for draft in parsed_files[path].symbols:
                node_id = symbol_id(
                    repo_id, path, draft.kind, draft.qualified_name, draft.signature
                )
                new_symbol_facts[node_id] = (draft.name, draft.qualified_name)
        changed_symbol_ids = set(old_symbol_facts) ^ set(new_symbol_facts)
        affected_names = {
            value
            for node_id in changed_symbol_ids
            for value in (*old_symbol_facts.get(node_id, ()), *new_symbol_facts.get(node_id, ()))
        }
        affected_reference_ids = storage.references_for_names(affected_names)

        new_generation = generation + 1
        repo_id, files, nodes, edges, shards, resolution = build_graph(
            root, sources, parsed_files, new_generation,
            strategy=strategy,
            old_fingerprints=old_fingerprints,
            cached_references=old_references,
            changed_file_ids=changed_file_ids,
            affected_reference_ids=affected_reference_ids,
            repository_id_override=repo_id,
        )
        # TI-05 O3: unchanged files' parsed facts have no consumer after
        # build_graph — release them before the write path.
        for path in current_paths & old_paths - reparsed:
            parsed_files.pop(path, None)
        old_cache = None
        new_nodes = {node.id: node for node in nodes}
        new_edges = {edge.id: edge for edge in edges}
        common_node_ids = old_node_ids & set(new_nodes)
        # TI-05 O1: _node_changed only meaningful for changed files (build is
        # deterministic: unchanged-file nodes are byte-identical). Fetch old
        # rows on demand for exactly that subset — delta equivalence is
        # guarded by the parity/delta tests.
        common_changed_file_nodes = {
            node_id for node_id in common_node_ids
            if new_nodes[node_id].file_id in changed_file_ids
        }
        changed_file_node_rows = storage.rows_by_ids("nodes", common_changed_file_nodes)
        updated_nodes = 0
        for node_id in common_changed_file_nodes:
            old_row = changed_file_node_rows.get(node_id)
            if old_row is not None and _node_changed(old_row, new_nodes[node_id]):
                updated_nodes += 1
        new_fingerprints = {shard.shard_id: shard.api_fingerprint for shard in shards}
        dirty = sorted(
            shard.shard_id for shard in shards
            if shard.boundary_dirty
        )
        file_shards = {item["path"]: item["shard_id"] for item in files}
        # TI-05 O1: the second updated_shards term only needs old File rows of
        # changed files.
        old_file_rows = [
            row for row in storage.rows_by_file_ids("nodes", changed_file_ids)
            if row["kind"] == "File" and row["shard_id"] is not None
        ]
        updated_shards = sorted(
            {file_shards[path] for path in reparsed if path in file_shards}
            | {row["shard_id"] for row in old_file_rows}
        )
        # TI-05 O1: impact frontier only consumes boundary edges.
        old_edge_dicts = old_boundary_edges
        new_edge_dicts = {edge.id: edge.to_dict() for edge in edges}
        impact = compute_impact_frontier(updated_shards, old_edge_dicts, new_edge_dicts)
        old_boundary_ids = {
            edge_id for edge_id, edge in old_boundary_edges.items()
            if '"scope": "boundary"' in edge.get("metadata", "")
            or '"scope":"boundary"' in edge.get("metadata", "")
        }
        new_boundary_ids = {
            edge_id for edge_id, edge in new_edge_dicts.items()
            if edge.get("metadata", {}).get("scope") == "boundary"
        }
        boundary_edges_reprocessed = len(old_boundary_ids ^ new_boundary_ids)
        delta = Delta(
            nodes_added=len(set(new_nodes) - old_node_ids),
            nodes_removed=len(old_node_ids - set(new_nodes)),
            nodes_updated=updated_nodes,
            edges_added=len(set(new_edges) - old_edge_ids),
            edges_removed=len(old_edge_ids - set(new_edges)),
            old_api_fingerprint=old_fingerprints,
            new_api_fingerprint=new_fingerprints,
            boundary_dirty=dirty,
            shards_updated=updated_shards,
            references_reprocessed=resolution.reprocessed,
            references_reused=resolution.reused,
            directly_affected_shards=impact["directly_affected_shards"],
            affected_boundary_edges=impact["affected_boundary_edges"],
            impact_frontier_size=impact["impact_frontier_size"],
            wide_impact=impact["wide_impact"],
        )
        # TI-05 O2: delta/impact/boundary are computed — the dict copies have
        # no further consumer (replace_snapshot uses the lists).
        del new_nodes, new_edges
        status_counts = {status: 0 for status in ("resolved", "ambiguous", "unresolved")}
        for reference in resolution.references:
            status_counts[reference.status] += 1
        metrics = Metrics(
            files_scanned=len(sources), files_parsed=len(reparsed) - parse_failures,
            parse_failures=parse_failures, syntax_error_files=syntax_error_files,
            nodes_created=len(nodes), edges_created=len(edges),
            raw_references=len(resolution.references),
            resolved_references=status_counts["resolved"],
            ambiguous_references=status_counts["ambiguous"],
            unresolved_references=status_counts["unresolved"],
            shards_created=len(shards),
            boundary_edges=sum(edge.metadata.get("scope") == "boundary" for edge in edges),
            files_reparsed=len(reparsed), files_reused=max(len(sources) - len(reparsed), 0),
            references_reprocessed=resolution.reprocessed, references_reused=resolution.reused,
            shards_updated=len(updated_shards), shards_reused=max(len(shards) - len(updated_shards), 0),
            boundary_edges_reprocessed=boundary_edges_reprocessed,
            boundary_edges_reused=max(len(new_boundary_ids) - boundary_edges_reprocessed, 0),
            impact_frontier_size=impact["impact_frontier_size"], wide_impact=impact["wide_impact"],
            changed_files=len(changed), affected_nodes=delta.nodes_added + delta.nodes_removed + delta.nodes_updated,
            affected_edges=delta.edges_added + delta.edges_removed,
        )
        storage.replace_snapshot(
            repo_id=repo_id, root=root, generation=new_generation, mode="incremental",
            files=files, nodes=nodes, edges=edges, shards=shards,
            raw_references=resolution.references, metrics=metrics,
        )
        metrics.database_size = storage.database_size
        metrics.incremental_time_ms = (time.perf_counter() - started) * 1000
        storage.connection.execute(
            "UPDATE graph_generation SET metrics=? WHERE repo_id=? AND generation=?",
            (json.dumps(metrics.to_dict(), sort_keys=True), repo_id, new_generation),
        )
        storage.connection.commit()
    return {
        "repo_id": repo_id, "graph_generation": new_generation, "changed": True,
        "changes": {"added": sorted(added), "modified": sorted(modified), "deleted": sorted(deleted)},
        "delta": delta.to_dict(), "metrics": metrics.to_dict(), "database": str(database),
    }
