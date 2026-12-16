from __future__ import annotations

import json
import os
import time
from pathlib import Path

from .graph import PARSER_FACTS_VERSION, build_graph, parsed_from_dict
from .execution_assets import (
    EXECUTION_INPUT_VERSION,
    STATUS_BUILT_EMPTY,
    STATUS_READY,
    build_execution_assets,
    collect_execution_assets,
    execution_assets_status,
    publish_execution_assets,
)
from .execution_targets import script_inventory_digest
from .identity import path_id, repository_id, symbol_id
from .impact import compute_impact_frontier
from .models import Delta, Edge, Metrics, Node, ParsedFile, RawReference, Shard
from .parser import parse_file_with_diagnostics
from .resolver import CALL_KIND_VERSION
from .scanner import scan_repository
from .shard import ShardStrategy
from .storage import LocalWriteSet, SQLiteStorage

# TI-09 (W2, issue-pilot #165) — frozen safety-switch threshold
# (TI_W2_IMPLEMENTATION_CONTRACT.md §4): when the per-table
# (deletes+upserts)/existing-rows ratio exceeds this constant the changed
# path falls back to a full replace_snapshot. Setting it to 0 permanently
# forces the full path (runtime downgrade lever). Implementation must not
# change this value on its own.
LOCAL_WRITE_FALLBACK_RATIO = 0.5


def _current_rss_mb() -> float | None:
    """Process working-set RSS in MiB, no extra dependencies (TI-08).

    win32: ctypes GetProcessMemoryInfo; POSIX: resource.getrusage.
    Returns None when the platform has no cheap sampler.
    """
    try:
        if os.name == "nt":
            import ctypes

            class _Counters(ctypes.Structure):  # PROCESS_MEMORY_COUNTERS
                _fields_ = [
                    ("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            kernel32 = ctypes.windll.kernel32
            psapi = ctypes.windll.psapi
            kernel32.GetCurrentProcess.restype = ctypes.c_void_p
            psapi.GetProcessMemoryInfo.argtypes = [
                ctypes.c_void_p, ctypes.POINTER(_Counters), ctypes.c_ulong,
            ]
            psapi.GetProcessMemoryInfo.restype = ctypes.c_int
            counters = _Counters()
            counters.cb = ctypes.sizeof(_Counters)
            if not psapi.GetProcessMemoryInfo(
                kernel32.GetCurrentProcess(), ctypes.byref(counters),
                ctypes.sizeof(_Counters),
            ):
                return None
            return counters.WorkingSetSize / (1024.0 * 1024.0)
        import resource  # POSIX only
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
    except (ImportError, OSError, AttributeError, ValueError):
        return None


def _compute_local_write_set(
    *,
    repo_id: str,
    changed_paths: set[str],
    deleted_paths: set[str],
    changed_file_ids: set[str],
    affected_reference_ids: set[str],
    added_node_ids: set[str],
    deleted_node_ids: set[str],
    updated_node_ids: set[str],
    added_edge_ids: set[str],
    deleted_edge_ids: set[str],
    old_references: dict[str, dict],
    old_boundary_edges: dict[str, dict],
    new_references: list[RawReference],
    new_nodes: dict[str, Node],
    new_edges: dict[str, Edge],
    files: list[dict],
    shards: list[Shard],
    updated_shards: set[str],
    old_shard_ids: set[str],
    old_row_counts: dict[str, int],
    generation: int,
) -> tuple[LocalWriteSet, dict[str, float]]:
    """TI-03 (W2): pure diff-set construction from the new graph and the old
    id snapshots. Rules are frozen in TI_W2_IMPLEMENTATION_CONTRACT.md §5.
    Must run before the TI-05 O2 release of the new_nodes/new_edges dicts.
    """
    write_set = LocalWriteSet()

    # -- nodes: deletes by id; upserts = added + updated (updated uses the
    #    same _node_changed verdict as the delta block -- no recomputation).
    write_set.delete_nodes = set(deleted_node_ids)
    write_set.upsert_nodes = [
        new_nodes[node_id]
        for node_id in sorted(added_node_ids | updated_node_ids)
    ]

    # -- edges: deletes by id; upserts = new ids + edges whose src belongs
    #    to a changed file + edges whose dst was added/updated/deleted
    #    (idempotent row-replace; identical same-id edges stay untouched).
    write_set.delete_edges = set(deleted_edge_ids)
    changed_file_symbol_ids = {
        node_id for node_id, node in new_nodes.items()
        if node.file_id in changed_file_ids
    }
    changed_symbol_ids = added_node_ids | deleted_node_ids | updated_node_ids
    upsert_edge_ids = (
        added_edge_ids
        | {
            edge_id for edge_id, edge in new_edges.items()
            if edge.src_id in changed_file_symbol_ids
            or edge.dst_id in changed_symbol_ids
        }
    )
    write_set.upsert_edges = [new_edges[edge_id] for edge_id in sorted(upsert_edge_ids)]

    # -- raw references: rewrite set = rows of changed files + affected ids
    #    + rows whose resolved target vanished; every rewritten row is
    #    deleted first and its new resolution (same id) upserted back.
    rewrite_reference_ids = {
        row["id"] for row in old_references.values()
        if row["file_id"] in changed_file_ids
        or row["id"] in affected_reference_ids
        or (row["resolved_symbol_id"] and row["resolved_symbol_id"] in deleted_node_ids)
    }
    write_set.delete_references = set(rewrite_reference_ids)
    old_reference_ids = set(old_references)
    write_set.upsert_references = [
        reference for reference in new_references
        if reference.id in rewrite_reference_ids or reference.id not in old_reference_ids
    ]

    # -- files / file_state: upsert every changed (added/modified/stale)
    #    path; delete deleted paths' rows. Build_graph file records lack
    #    repo_id/generation -- enriched here for the storage upsert.
    files_by_path = {item["path"]: item for item in files}
    upsert_paths = sorted(changed_paths & set(files_by_path))
    write_set.upsert_files = [
        {**files_by_path[path], "repo_id": repo_id, "generation": generation}
        for path in upsert_paths
    ]
    write_set.upsert_file_states = [
        {
            "file_id": files_by_path[path]["file_id"], "path": path,
            "source_hash": files_by_path[path]["source_hash"], "generation": generation,
        }
        for path in upsert_paths
    ]
    write_set.delete_files = {path_id(repo_id, "File", path) for path in deleted_paths}

    # -- shards: upsert updated/new shard rows; delete vanished shard ids.
    #    Phase 3 §5 third clause: shards referenced by boundary edges whose
    #    endpoints changed must be re-written too (their nodes_count /
    #    edges_count / fingerprint rows change even when no file of theirs
    #    was edited — e.g. a re-resolved ambiguous caller adds a new
    #    cross-shard boundary edge).
    new_shard_ids = {shard.shard_id for shard in shards}
    boundary_touched_shards: set[str] = set()
    for edge_id in deleted_edge_ids:
        old_row = old_boundary_edges.get(edge_id)
        if old_row is None:
            continue
        metadata = json.loads(old_row["metadata"] or "{}")
        boundary_touched_shards.update(
            {metadata.get("src_shard_id"), metadata.get("dst_shard_id")}
        )
    for edge_id in upsert_edge_ids:
        edge = new_edges.get(edge_id)
        if edge is None or edge.metadata.get("scope") != "boundary":
            continue
        boundary_touched_shards.update(
            {edge.metadata.get("src_shard_id"), edge.metadata.get("dst_shard_id")}
        )
    boundary_touched_shards.discard(None)
    effective_shard_upserts = (
        updated_shards
        | (boundary_touched_shards & new_shard_ids)
        | (new_shard_ids - old_shard_ids)
    )
    write_set.delete_shards = set(old_shard_ids - new_shard_ids)
    write_set.upsert_shards = [
        shard for shard in shards if shard.shard_id in effective_shard_upserts
    ]

    # -- TI-09 ratio (frozen contract §4): per-table (delete+upsert)/rows.
    deltas = {
        "files": len(write_set.delete_files) + len(write_set.upsert_files),
        "file_state": len(write_set.delete_files) + len(write_set.upsert_file_states),
        "nodes": len(write_set.delete_nodes) + len(write_set.upsert_nodes),
        "edges": len(write_set.delete_edges) + len(write_set.upsert_edges),
        "raw_references": len(write_set.delete_references) + len(write_set.upsert_references),
        "shards": len(write_set.delete_shards) + len(write_set.upsert_shards),
    }
    ratios = {
        table: deltas[table] / max(old_row_counts.get(table, 1), 1)
        for table in deltas
    }
    return write_set, ratios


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
    files_row = storage.row("SELECT COUNT(*) AS count FROM files")
    files_count = int(files_row["count"] or 0) if files_row else 0
    if files_count > 0 and total == 0:
        return False
    return (
        total == int(row["parser_current"] or 0)
        == int(row["call_current"] or 0)
    )


def _execution_reuse_or_build(
    storage: SQLiteStorage, *, database: Path, repo_id: str, root: Path,
    generation: int, sources, provider, input_version: int,
) -> dict:
    """Build switch on, no base change: reuse fresh assets or build once."""
    status = execution_assets_status(
        database, enabled=True, expected_input_version=input_version)
    rebuild_reason = "assets_missing_or_stale"
    if status["status"] in (STATUS_READY, STATUS_BUILT_EMPTY):
        manifest = status.get("manifest")
        manifest = manifest if isinstance(manifest, dict) else {}
        try:
            current_inventory_digest = script_inventory_digest(root)
        except Exception:  # noqa: BLE001 - rebuild path reports scan errors
            current_inventory_digest = None
        stored_inventory_digest = manifest.get("script_inventory_digest")
        if (isinstance(stored_inventory_digest, str)
                and stored_inventory_digest == current_inventory_digest):
            return {
                "status": status["status"],
                "reused": True,
                "reason": "reused_fresh_assets",
                "fact_count": status["counts"]["facts"],
                "relation_count": status["counts"]["relations"],
                "manifest": status.get("manifest"),
                "cost_ms": 0.0,
            }
        rebuild_reason = "script_inventory_changed"
    parsed_files = {}
    if provider is not None:
        cache = storage.parser_cache(repo_id)
        parsed_files = {path: parsed_from_dict(value) for path, value in cache.items()}
    started = time.perf_counter()
    try:
        result = build_execution_assets(
            storage, repo_id=repo_id, root=root, generation=generation,
            provider=provider, sources=sources, parsed_files=parsed_files,
            input_version=input_version, update_mode="full_rebuild",
        )
        result["reused"] = False
        result["reason"] = rebuild_reason
        return result
    except Exception as error:
        return {
            "status": "failed",
            "reason": f"{type(error).__name__}: {error}",
            "update_mode": "full_rebuild",
            "reused": False,
            "cost_ms": round((time.perf_counter() - started) * 1000, 3),
        }


def incremental_update(
    repo: str | Path, database: str | Path | None = None, *, strategy: ShardStrategy | None = None,
    repository_id_override: str | None = None,
    build_execution: bool = False,
    execution_provider=None,
    execution_input_version: int = EXECUTION_INPUT_VERSION,
) -> dict:
    started = time.perf_counter()
    # TI-08 (W2): phase timings + peak RSS. Samples are taken at phase
    # boundaries only (no background thread, no extra dependencies).
    rss_samples: list[float] = []
    scan_phase_started = started

    def _sample_rss() -> None:
        value = _current_rss_mb()
        if value is not None:
            rss_samples.append(value)

    _sample_rss()
    root = Path(repo).resolve()
    database = Path(database).resolve() if database else root / ".provenlattice" / "codegraph.db"
    repo_id = repository_id_override or repository_id(root)
    sources = scan_repository(root)
    parse_phase_started = time.perf_counter()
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
                    "run `provenlattice index <repo>` to rebuild"
                )
            _sample_rss()
            elapsed_ms = (time.perf_counter() - started) * 1000
            fast_result = {
                "repo_id": repo_id,
                "graph_generation": generation,
                "changed": False,
                "delta": Delta().to_dict(),
                "metrics": Metrics(
                    files_scanned=len(sources), files_reused=len(sources),
                    shards_reused=len(old_fingerprints),
                    database_size=storage.database_size,
                ).to_dict(),
                "phases": {
                    "scan_ms": round((parse_phase_started - scan_phase_started) * 1000, 3),
                    "parse_ms": 0.0, "build_ms": 0.0, "write_ms": 0.0,
                    "total_ms": round(elapsed_ms, 3),
                },
                "write_mode": "none",
                "fallback_reason": None,
                "peak_rss_mb": round(max(rss_samples), 3) if rss_samples else None,
            }
            if build_execution:
                fast_result["execution"] = _execution_reuse_or_build(
                    storage, database=database, repo_id=repo_id, root=root,
                    generation=generation, sources=sources,
                    provider=execution_provider, input_version=execution_input_version,
                )
            return fast_result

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
        old_node_ids = (
            storage.snapshot_id_sets("nodes")
            - storage.layer_id_set("nodes", "knowledge")
        )
        old_edge_ids = (
            storage.snapshot_id_sets("edges")
            - storage.layer_id_set("edges", "knowledge")
        )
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
                    raise RuntimeError(
                        f"missing parser cache for unchanged file: {path}; "
                        "run `provenlattice index <repo>` to rebuild"
                    )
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
        build_phase_started = time.perf_counter()
        repo_id, files, nodes, edges, shards, resolution = build_graph(
            root, sources, parsed_files, new_generation,
            strategy=strategy,
            old_fingerprints=old_fingerprints,
            cached_references=old_references,
            changed_file_ids=changed_file_ids,
            affected_reference_ids=affected_reference_ids,
            repository_id_override=repo_id,
        )
        build_phase_ended = time.perf_counter()
        execution_payload = None
        execution_collect_error = None
        execution_collect_started = None
        execution_provider_cost = None
        if build_execution:
            execution_collect_started = time.perf_counter()
            provider_started = time.perf_counter()
            try:
                facts, relations = collect_execution_assets(
                    execution_provider, root, sources, parsed_files, new_generation)
                execution_provider_cost = (
                    time.perf_counter() - provider_started) * 1000
                execution_payload = (facts, relations)
            except Exception as error:
                execution_collect_error = f"{type(error).__name__}: {error}"
        # TI-05 O3: unchanged files' parsed facts have no consumer after
        # build_graph — release them before the write path.
        for path in current_paths & old_paths - reparsed:
            parsed_files.pop(path, None)
        old_cache = None
        new_nodes = {node.id: node for node in nodes}
        new_edges = {edge.id: edge for edge in edges}
        common_node_ids = old_node_ids & set(new_nodes)
        added_node_ids = set(new_nodes) - old_node_ids
        deleted_node_ids = old_node_ids - set(new_nodes)
        added_edge_ids = set(new_edges) - old_edge_ids
        deleted_edge_ids = old_edge_ids - set(new_edges)
        # TI-05 O1: _node_changed only meaningful for changed files (build is
        # deterministic: unchanged-file nodes are byte-identical). Fetch old
        # rows on demand for exactly that subset — delta equivalence is
        # guarded by the parity/delta tests.
        common_changed_file_nodes = {
            node_id for node_id in common_node_ids
            if new_nodes[node_id].file_id in changed_file_ids
        }
        changed_file_node_rows = storage.rows_by_ids("nodes", common_changed_file_nodes)
        updated_node_ids: set[str] = set()
        for node_id in common_changed_file_nodes:
            old_row = changed_file_node_rows.get(node_id)
            if old_row is not None and _node_changed(old_row, new_nodes[node_id]):
                updated_node_ids.add(node_id)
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
            nodes_added=len(added_node_ids),
            nodes_removed=len(deleted_node_ids),
            nodes_updated=len(updated_node_ids),
            edges_added=len(added_edge_ids),
            edges_removed=len(deleted_edge_ids),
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
        # TI-03 (W2): build the targeted write set here — after the delta
        # block and BEFORE the TI-05 O2 release below (frozen anchor
        # F5/F6, TI_W2_IMPLEMENTATION_CONTRACT.md §3).
        write_set, write_ratios = _compute_local_write_set(
            repo_id=repo_id,
            changed_paths=changed,
            deleted_paths=deleted,
            changed_file_ids=changed_file_ids,
            affected_reference_ids=affected_reference_ids,
            added_node_ids=added_node_ids,
            deleted_node_ids=deleted_node_ids,
            updated_node_ids=updated_node_ids,
            added_edge_ids=added_edge_ids,
            deleted_edge_ids=deleted_edge_ids,
            old_references=old_references,
            old_boundary_edges=old_boundary_edges,
            new_references=resolution.references,
            new_nodes=new_nodes,
            new_edges=new_edges,
            files=files,
            shards=shards,
            updated_shards=set(updated_shards),
            old_shard_ids=set(old_fingerprints),
            old_row_counts={
                "files": len(old_states),
                "file_state": len(old_states),
                "nodes": len(old_node_ids),
                "edges": len(old_edge_ids),
                "raw_references": len(old_references),
                "shards": len(old_fingerprints),
            },
            generation=new_generation,
        )
        # TI-05 O2: delta/impact/boundary are computed and the write set is
        # built — the dict copies have no further consumer (the write path
        # consumes the lists / the write set).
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
        write_phase_started = time.perf_counter()
        write_ratio = max(write_ratios.values(), default=0.0)
        if write_ratio <= LOCAL_WRITE_FALLBACK_RATIO:
            # TI-03/TI-04: targeted local write (single transaction).
            # TI-09 fail-closed: any exception has already rolled the local
            # transaction back; retry with the full replace_snapshot. If the
            # full rebuild also fails the error propagates — a partial local
            # commit is never left behind.
            try:
                storage.apply_local_update(
                    repo_id=repo_id, root=root, generation=new_generation,
                    mode="incremental-local", write_set=write_set, metrics=metrics,
                )
                write_mode = "local"
                fallback_reason = None
            except Exception as error:
                storage.replace_snapshot(
                    repo_id=repo_id, root=root, generation=new_generation,
                    mode="incremental", files=files, nodes=nodes, edges=edges,
                    shards=shards, raw_references=resolution.references, metrics=metrics,
                )
                write_mode = "full"
                fallback_reason = f"local_write_exception:{type(error).__name__}"
        else:
            storage.replace_snapshot(
                repo_id=repo_id, root=root, generation=new_generation,
                mode="incremental", files=files, nodes=nodes, edges=edges,
                shards=shards, raw_references=resolution.references, metrics=metrics,
            )
            write_mode = "full"
            fallback_reason = "diff_ratio_over_threshold"
        metrics.database_size = storage.database_size
        metrics.incremental_time_ms = (time.perf_counter() - started) * 1000
        storage.connection.execute(
            "UPDATE graph_generation SET metrics=? WHERE repo_id=? AND generation=?",
            (json.dumps(metrics.to_dict(), sort_keys=True), repo_id, new_generation),
        )
        storage.connection.commit()
        if build_execution:
            execution_result = None
            if execution_collect_error is not None:
                execution_result = {
                    "status": "failed",
                    "reason": execution_collect_error,
                    "update_mode": "full_rebuild",
                    "cost_ms": round(
                        (time.perf_counter() - execution_collect_started) * 1000, 3),
                }
            else:
                facts, relations = execution_payload
                try:
                    execution_result = publish_execution_assets(
                        storage, repo_id=repo_id, generation=new_generation,
                        facts=facts, relations=relations,
                        input_version=execution_input_version,
                        update_mode="full_rebuild",
                        provider_cost_ms=execution_provider_cost,
                        started_at=execution_collect_started,
                        script_inventory_digest=script_inventory_digest(root),
                    )
                    execution_result["reused"] = False
                    execution_result["reason"] = "base_generation_changed"
                except Exception as error:
                    execution_result = {
                        "status": "failed",
                        "reason": f"{type(error).__name__}: {error}",
                        "update_mode": "full_rebuild",
                        "cost_ms": round(
                            (time.perf_counter() - execution_collect_started) * 1000, 3),
                    }
        _sample_rss()
        write_phase_ended = time.perf_counter()
        phases = {
            "scan_ms": round((parse_phase_started - scan_phase_started) * 1000, 3),
            "parse_ms": round((build_phase_started - parse_phase_started) * 1000, 3),
            "build_ms": round((build_phase_ended - build_phase_started) * 1000, 3),
            "write_ms": round((write_phase_ended - write_phase_started) * 1000, 3),
            "total_ms": round(metrics.incremental_time_ms, 3),
        }
    result = {
        "repo_id": repo_id, "graph_generation": new_generation, "changed": True,
        "changes": {"added": sorted(added), "modified": sorted(modified), "deleted": sorted(deleted)},
        "delta": delta.to_dict(), "metrics": metrics.to_dict(), "database": str(database),
        "phases": phases,
        "write_mode": write_mode,
        "fallback_reason": fallback_reason,
        "peak_rss_mb": round(max(rss_samples), 3) if rss_samples else None,
        "write_ratio": round(write_ratio, 4),
    }
    if build_execution:
        result["execution"] = execution_result
    return result
