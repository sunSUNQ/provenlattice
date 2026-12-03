from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

from .models import Edge, Metrics, Node, RawReference, Shard


SCHEMA = """
PRAGMA foreign_keys = OFF;
CREATE TABLE IF NOT EXISTS repositories (
    repo_id TEXT PRIMARY KEY, root_path TEXT NOT NULL, name TEXT NOT NULL,
    current_generation INTEGER NOT NULL, metadata TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS files (
    file_id TEXT PRIMARY KEY, repo_id TEXT NOT NULL, shard_id TEXT NOT NULL,
    path TEXT NOT NULL, language TEXT NOT NULL, source_hash TEXT NOT NULL,
    generation INTEGER NOT NULL, UNIQUE(repo_id, path)
);
CREATE TABLE IF NOT EXISTS shards (
    shard_id TEXT PRIMARY KEY, repo_id TEXT NOT NULL, path TEXT NOT NULL,
    nodes_count INTEGER NOT NULL, edges_count INTEGER NOT NULL,
    public_symbols TEXT NOT NULL, api_fingerprint TEXT NOT NULL,
    generation INTEGER NOT NULL, boundary_dirty INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS nodes (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, repo_id TEXT NOT NULL,
    shard_id TEXT, file_id TEXT, name TEXT NOT NULL, qualified_name TEXT NOT NULL,
    language TEXT, start_line INTEGER, end_line INTEGER, signature TEXT,
    source_hash TEXT, generation INTEGER NOT NULL, metadata TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS edges (
    id TEXT PRIMARY KEY, src_id TEXT NOT NULL, dst_id TEXT NOT NULL,
    type TEXT NOT NULL, provenance TEXT NOT NULL, confidence REAL NOT NULL,
    generation INTEGER NOT NULL, metadata TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS shard_edges (
    edge_id TEXT PRIMARY KEY, src_shard_id TEXT NOT NULL,
    dst_shard_id TEXT NOT NULL, edge_type TEXT NOT NULL,
    raw_reference_id TEXT
);
CREATE TABLE IF NOT EXISTS raw_references (
    id TEXT PRIMARY KEY, repo_id TEXT NOT NULL, file_id TEXT NOT NULL,
    owner_symbol_id TEXT NOT NULL, raw_name TEXT NOT NULL,
    reference_type TEXT NOT NULL, target_module TEXT,
    start_line INTEGER, end_line INTEGER,
    status TEXT NOT NULL CHECK(status IN ('resolved', 'ambiguous', 'unresolved')),
    candidate_symbols TEXT NOT NULL, resolved_symbol_id TEXT,
    resolution_strategy TEXT NOT NULL, provenance TEXT NOT NULL,
    confidence REAL NOT NULL, generation INTEGER NOT NULL, metadata TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS raw_evidence_links (
    id TEXT PRIMARY KEY, repository_id TEXT NOT NULL,
    source_node_id TEXT NOT NULL, raw_anchor TEXT NOT NULL,
    anchor_type TEXT NOT NULL, candidate_targets TEXT NOT NULL,
    resolved_target_id TEXT,
    resolution_status TEXT NOT NULL CHECK(resolution_status IN ('resolved','ambiguous','unresolved')),
    resolution_strategy TEXT NOT NULL, provenance TEXT NOT NULL,
    confidence REAL NOT NULL, generation INTEGER NOT NULL, metadata TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS document_state (
    document_id TEXT PRIMARY KEY, repository_id TEXT NOT NULL,
    path TEXT NOT NULL, content_hash TEXT NOT NULL,
    document_version INTEGER NOT NULL, generation INTEGER NOT NULL,
    UNIQUE(repository_id, path)
);
CREATE TABLE IF NOT EXISTS file_state (
    file_id TEXT PRIMARY KEY, path TEXT NOT NULL, source_hash TEXT NOT NULL,
    generation INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS graph_generation (
    repo_id TEXT NOT NULL, generation INTEGER NOT NULL, created_at TEXT NOT NULL,
    mode TEXT NOT NULL, metrics TEXT NOT NULL, PRIMARY KEY(repo_id, generation)
);
CREATE INDEX IF NOT EXISTS idx_nodes_qualified_name ON nodes(qualified_name);
CREATE INDEX IF NOT EXISTS idx_nodes_file_id ON nodes(file_id);
CREATE INDEX IF NOT EXISTS idx_nodes_shard_id ON nodes(shard_id);
CREATE INDEX IF NOT EXISTS idx_edges_src_id ON edges(src_id);
CREATE INDEX IF NOT EXISTS idx_edges_dst_id ON edges(dst_id);
CREATE INDEX IF NOT EXISTS idx_edges_type ON edges(type);
CREATE INDEX IF NOT EXISTS idx_shard_edges_src ON shard_edges(src_shard_id);
CREATE INDEX IF NOT EXISTS idx_shard_edges_dst ON shard_edges(dst_shard_id);
CREATE INDEX IF NOT EXISTS idx_shard_edges_raw_reference ON shard_edges(raw_reference_id);
CREATE INDEX IF NOT EXISTS idx_files_shard_id ON files(shard_id);
CREATE INDEX IF NOT EXISTS idx_raw_references_name ON raw_references(raw_name);
CREATE INDEX IF NOT EXISTS idx_raw_references_file ON raw_references(file_id);
CREATE INDEX IF NOT EXISTS idx_raw_references_owner ON raw_references(owner_symbol_id);
CREATE INDEX IF NOT EXISTS idx_raw_references_resolved ON raw_references(resolved_symbol_id);
CREATE INDEX IF NOT EXISTS idx_evidence_source ON raw_evidence_links(source_node_id);
CREATE INDEX IF NOT EXISTS idx_evidence_anchor ON raw_evidence_links(raw_anchor);
CREATE INDEX IF NOT EXISTS idx_evidence_resolved ON raw_evidence_links(resolved_target_id);
CREATE INDEX IF NOT EXISTS idx_document_state_path ON document_state(repository_id, path);
"""


class SQLiteStorage:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.path)
        self.connection.row_factory = sqlite3.Row
        # Set when a component (the analysis store) writes inside a transaction
        # it expects this object to close. Committing on close turns a scope of
        # per-file publishes into one durable transaction -- see
        # AnalysisStore.__init__ for the measurement behind it.
        self._commit_on_close = False
        self.connection.executescript(SCHEMA)
        # V0.3 introduced the reverse boundary index. Backfill snapshots created
        # by V0.2 once, before they are frozen as an Overlay base.
        self.connection.execute(
            """INSERT OR IGNORE INTO shard_edges
               SELECT id, json_extract(metadata, '$.src_shard_id'),
                      json_extract(metadata, '$.dst_shard_id'), type,
                      json_extract(metadata, '$.raw_reference_id')
               FROM edges
               WHERE json_extract(metadata, '$.scope')='boundary'
                 AND json_extract(metadata, '$.src_shard_id') IS NOT NULL
                 AND json_extract(metadata, '$.dst_shard_id') IS NOT NULL"""
        )
        self.connection.commit()

    def close(self) -> None:
        if self._commit_on_close:
            self._commit_on_close = False
            self.connection.commit()
        self.connection.close()

    def __enter__(self) -> "SQLiteStorage":
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if exc_type is not None:
            # A failure anywhere in the scope discards the whole scope rather
            # than publishing the files it had already reached: the analysis
            # freshness contract is per file, but a partially applied scope is
            # still a state nobody asked for.
            self._commit_on_close = False
            try:
                self.connection.rollback()
            finally:
                self.connection.close()
            return
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        try:
            yield self.connection
            self.connection.commit()
        except Exception:
            self.connection.rollback()
            raise

    @property
    def database_size(self) -> int:
        return self.path.stat().st_size if self.path.exists() else 0

    def current_generation(self, repo_id: str) -> int:
        row = self.connection.execute(
            "SELECT current_generation FROM repositories WHERE repo_id = ?", (repo_id,)
        ).fetchone()
        return int(row[0]) if row else 0

    def repository(self) -> dict | None:
        row = self.connection.execute("SELECT * FROM repositories LIMIT 1").fetchone()
        return dict(row) if row else None

    def file_states(self, repo_id: str) -> dict[str, dict]:
        rows = self.connection.execute(
            "SELECT file_id, path, source_hash, generation FROM file_state"
        ).fetchall()
        return {row["path"]: dict(row) for row in rows}

    def parser_cache(self, repo_id: str) -> dict[str, dict]:
        rows = self.connection.execute(
            "SELECT qualified_name, metadata FROM nodes WHERE repo_id = ? AND kind = 'File'",
            (repo_id,),
        ).fetchall()
        result: dict[str, dict] = {}
        for row in rows:
            metadata = json.loads(row["metadata"])
            result[metadata["relative_path"]] = metadata.get("parsed", {})
        return result

    def snapshot_ids(self, table: str) -> dict[str, dict]:
        if table not in {"nodes", "edges"}:
            raise ValueError("unsupported snapshot table")
        return {row["id"]: dict(row) for row in self.connection.execute(f"SELECT * FROM {table}")}

    # TI-05 (W1) — targeted read-only snapshots. `snapshot_id_sets` keeps only
    # id sets in memory; `rows_by_ids` / `rows_by_file_ids` / `boundary_edges`
    # fetch full rows on demand for the small affected subsets.
    def snapshot_id_sets(self, table: str) -> set[str]:
        if table not in {"nodes", "edges"}:
            raise ValueError("unsupported snapshot table")
        return {row["id"] for row in self.connection.execute(f"SELECT id FROM {table}")}

    def layer_id_set(self, table: str, layer: str) -> set[str]:
        """Ids of one metadata layer (`code` by default when absent)."""
        if table not in {"nodes", "edges"}:
            raise ValueError("unsupported layer table")
        rows = self.connection.execute(
            f"SELECT id FROM {table} "
            "WHERE COALESCE(json_extract(metadata, '$.layer'), 'code') = ?",
            (layer,),
        )
        return {row["id"] for row in rows}

    def rows_by_ids(self, table: str, ids: set[str], batch: int = 500) -> dict[str, dict]:
        if table != "nodes":
            raise ValueError("rows_by_ids supports nodes only")
        if not ids:
            return {}
        result: dict[str, dict] = {}
        ordered = sorted(ids)
        for start in range(0, len(ordered), batch):
            chunk = ordered[start:start + batch]
            placeholders = ",".join("?" for _ in chunk)
            for row in self.connection.execute(
                f"SELECT * FROM nodes WHERE id IN ({placeholders})", tuple(chunk)
            ):
                result[row["id"]] = dict(row)
        return result

    def rows_by_file_ids(self, table: str, file_ids: set[str], batch: int = 500) -> list[dict]:
        if table != "nodes":
            raise ValueError("rows_by_file_ids supports nodes only")
        if not file_ids:
            return []
        result: list[dict] = []
        ordered = sorted(file_ids)
        for start in range(0, len(ordered), batch):
            chunk = ordered[start:start + batch]
            placeholders = ",".join("?" for _ in chunk)
            for row in self.connection.execute(
                f"SELECT * FROM nodes WHERE file_id IN ({placeholders})", tuple(chunk)
            ):
                result.append(dict(row))
        return result

    def boundary_edges(self) -> dict[str, dict]:
        return {
            row["id"]: dict(row)
            for row in self.connection.execute(
                "SELECT * FROM edges WHERE "
                "json_extract(metadata, '$.scope') = 'boundary'"
            )
        }

    def shard_fingerprints(self) -> dict[str, str]:
        return {
            row["shard_id"]: row["api_fingerprint"]
            for row in self.connection.execute("SELECT shard_id, api_fingerprint FROM shards")
        }

    def raw_reference_cache(self, repo_id: str) -> dict[str, dict]:
        return {
            row["id"]: dict(row)
            for row in self.connection.execute(
                "SELECT * FROM raw_references WHERE repo_id = ?", (repo_id,)
            )
        }

    def references_for_names(self, names: set[str]) -> set[str]:
        if not names:
            return set()
        short_names = {name.rsplit(".", 1)[-1] for name in names}
        values = sorted(names | short_names)
        placeholders = ",".join("?" for _ in values)
        rows = self.connection.execute(
            f"SELECT id FROM raw_references WHERE raw_name IN ({placeholders})",
            tuple(values),
        )
        return {row["id"] for row in rows}

    # ------------------------------------------------------------------
    # TI-04 (W2, issue-pilot #165) — targeted write primitives. Additive:
    # no schema change, replace_snapshot untouched. All statements are
    # delete-by-id / upsert-by-primary-key; there is no bulk DELETE FROM
    # here (full-rebuild stays replace_snapshot's job).
    #
    # Frozen contract TI_W2_IMPLEMENTATION_CONTRACT.md §5:
    #   delete order  shard_edges -> edges -> raw_references -> nodes
    #                 -> shards -> file_state -> files
    #   upsert order  files -> file_state -> nodes -> edges
    #                 -> shard_edges -> raw_references -> shards
    # Delete cascades (files -> nodes/edges/references) are pre-computed
    # into the explicit id sets by _compute_local_write_set; the storage
    # layer never re-derives graph semantics.
    # ------------------------------------------------------------------

    @staticmethod
    def _delete_by_id(connection: sqlite3.Connection, table: str, column: str,
                      ids: set[str], batch: int = 500,
                      keep_knowledge: bool = False) -> int:
        if not ids:
            return 0
        removed = 0
        ordered = sorted(ids)
        # `nodes` and `edges` carry the knowledge layer in the same tables.
        # The local write path must never delete it: incremental updates only
        # own the code layer (the full rebuild has the same guard).
        guard = (
            " AND COALESCE(json_extract(metadata, '$.layer'), 'code') != 'knowledge'"
            if keep_knowledge else ""
        )
        for start in range(0, len(ordered), batch):
            chunk = ordered[start:start + batch]
            placeholders = ",".join("?" for _ in chunk)
            cursor = connection.execute(
                f"DELETE FROM {table} WHERE {column} IN ({placeholders}){guard}",
                tuple(chunk),
            )
            removed += cursor.rowcount
        return removed

    @staticmethod
    def _upsert(connection: sqlite3.Connection, table: str, columns: tuple[str, ...],
                primary_key: str, rows: list[tuple], batch: int = 500) -> int:
        if not rows:
            return 0
        placeholders = ",".join("?" for _ in columns)
        assignments = ",".join(f"{column}=excluded.{column}" for column in columns)
        statement = (
            f"INSERT INTO {table}({','.join(columns)}) VALUES({placeholders}) "
            f"ON CONFLICT({primary_key}) DO UPDATE SET {assignments}"
        )
        written = 0
        for start in range(0, len(rows), batch):
            connection.executemany(statement, rows[start:start + batch])
            written += len(rows[start:start + batch])
        return written

    # -- targeted deletes -------------------------------------------------

    def delete_edges_by_id(self, connection: sqlite3.Connection, edge_ids: set[str]) -> int:
        """Delete edges plus their shard_edges boundary rows.

        Knowledge-layer edges are preserved; the code-layer update never owns
        them (mirrors `replace_snapshot`).
        """
        self._delete_by_id(connection, "shard_edges", "edge_id", edge_ids)
        return self._delete_by_id(connection, "edges", "id", edge_ids,
                                  keep_knowledge=True)

    def delete_nodes_by_id(self, connection: sqlite3.Connection, node_ids: set[str]) -> int:
        return self._delete_by_id(connection, "nodes", "id", node_ids,
                                  keep_knowledge=True)

    def delete_references_by_id(self, connection: sqlite3.Connection,
                                reference_ids: set[str]) -> int:
        return self._delete_by_id(connection, "raw_references", "id", reference_ids)

    def delete_shards_by_id(self, connection: sqlite3.Connection, shard_ids: set[str]) -> int:
        return self._delete_by_id(connection, "shards", "shard_id", shard_ids)

    def delete_files_by_id(self, connection: sqlite3.Connection, file_ids: set[str]) -> int:
        """Delete file_state + files rows. Node/edge/reference cascades for
        these files arrive as explicit id sets (frozen contract §5)."""
        self._delete_by_id(connection, "file_state", "file_id", file_ids)
        return self._delete_by_id(connection, "files", "file_id", file_ids)

    # -- targeted upserts (full-column ON CONFLICT row replace) ----------

    def upsert_files(self, connection: sqlite3.Connection, files: list[dict]) -> int:
        """`files` rows must carry file_id/repo_id/shard_id/path/language/
        source_hash/generation (write-set builder enriches build_graph's
        file records with repo_id + generation)."""
        columns = ("file_id", "repo_id", "shard_id", "path", "language",
                   "source_hash", "generation")
        rows = [
            (item["file_id"], item["repo_id"], item["shard_id"], item["path"],
             item["language"], item["source_hash"], item["generation"])
            for item in files
        ]
        return self._upsert(connection, "files", columns, "file_id", rows)

    def upsert_file_states(self, connection: sqlite3.Connection, file_states: list[dict]) -> int:
        columns = ("file_id", "path", "source_hash", "generation")
        rows = [
            (item["file_id"], item["path"], item["source_hash"], item["generation"])
            for item in file_states
        ]
        return self._upsert(connection, "file_state", columns, "file_id", rows)

    def upsert_nodes(self, connection: sqlite3.Connection, nodes: list[Node]) -> int:
        columns = ("id", "kind", "repo_id", "shard_id", "file_id", "name",
                   "qualified_name", "language", "start_line", "end_line",
                   "signature", "source_hash", "generation", "metadata")
        rows = [
            (node.id, node.kind, node.repo_id, node.shard_id, node.file_id,
             node.name, node.qualified_name, node.language, node.start_line,
             node.end_line, node.signature, node.source_hash, node.generation,
             json.dumps(node.metadata, sort_keys=True))
            for node in nodes
        ]
        return self._upsert(connection, "nodes", columns, "id", rows)

    def upsert_edges(self, connection: sqlite3.Connection, edges: list[Edge]) -> int:
        columns = ("id", "src_id", "dst_id", "type", "provenance", "confidence",
                   "generation", "metadata")
        rows = [
            (edge.id, edge.src_id, edge.dst_id, edge.type, edge.provenance,
             edge.confidence, edge.generation, json.dumps(edge.metadata, sort_keys=True))
            for edge in edges
        ]
        return self._upsert(connection, "edges", columns, "id", rows)

    def upsert_shard_edges(self, connection: sqlite3.Connection, edges: list[Edge]) -> int:
        """Boundary rows only, mirroring replace_snapshot's shard_edges insert."""
        columns = ("edge_id", "src_shard_id", "dst_shard_id", "edge_type",
                   "raw_reference_id")
        rows = [
            (edge.id, edge.metadata["src_shard_id"], edge.metadata["dst_shard_id"],
             edge.type, edge.metadata.get("raw_reference_id"))
            for edge in edges
            if edge.metadata.get("scope") == "boundary"
            and edge.metadata.get("src_shard_id")
            and edge.metadata.get("dst_shard_id")
        ]
        return self._upsert(connection, "shard_edges", columns, "edge_id", rows)

    def upsert_references(self, connection: sqlite3.Connection,
                          references: list[RawReference]) -> int:
        columns = ("id", "repo_id", "file_id", "owner_symbol_id", "raw_name",
                   "reference_type", "target_module", "start_line", "end_line",
                   "status", "candidate_symbols", "resolved_symbol_id",
                   "resolution_strategy", "provenance", "confidence",
                   "generation", "metadata")
        rows = [
            (reference.id, reference.repo_id, reference.file_id,
             reference.owner_symbol_id, reference.raw_name,
             reference.reference_type, reference.target_module,
             reference.start_line, reference.end_line, reference.status,
             json.dumps(reference.candidate_symbols), reference.resolved_symbol_id,
             reference.resolution_strategy, reference.provenance,
             reference.confidence, reference.generation,
             json.dumps(reference.metadata, sort_keys=True))
            for reference in references
        ]
        return self._upsert(connection, "raw_references", columns, "id", rows)

    def upsert_shards(self, connection: sqlite3.Connection, shards: list[Shard]) -> int:
        columns = ("shard_id", "repo_id", "path", "nodes_count", "edges_count",
                   "public_symbols", "api_fingerprint", "generation", "boundary_dirty")
        rows = [
            (shard.shard_id, shard.repo_id, shard.path, shard.nodes_count,
             shard.edges_count, json.dumps(shard.public_symbols),
             shard.api_fingerprint, shard.generation, int(shard.boundary_dirty))
            for shard in shards
        ]
        return self._upsert(connection, "shards", columns, "shard_id", rows)

    # -- composite entry --------------------------------------------------

    def apply_local_update(
        self,
        *,
        repo_id: str,
        root: Path,
        generation: int,
        mode: str,
        write_set: "LocalWriteSet",
        metrics: Metrics,
    ) -> dict:
        """One-transaction targeted write (TI-04/06, frozen contract §5/§6).

        Graph Generation is the single visibility pointer: the
        graph_generation row and repositories.current_generation are updated
        in this same transaction. Row generation is last-write bookkeeping
        only (upserted rows carry `generation`; untouched rows keep theirs).
        Any exception rolls the whole transaction back — callers may then
        fall back to replace_snapshot (TI-09 fail-closed).
        """
        with self.transaction() as connection:
            # deletes, frozen order
            self.delete_edges_by_id(connection, write_set.delete_edges)
            self.delete_references_by_id(connection, write_set.delete_references)
            self.delete_nodes_by_id(connection, write_set.delete_nodes)
            self.delete_shards_by_id(connection, write_set.delete_shards)
            self.delete_files_by_id(connection, write_set.delete_files)
            # upserts, frozen order
            upserted = 0
            upserted += self.upsert_files(connection, write_set.upsert_files)
            upserted += self.upsert_file_states(connection, write_set.upsert_file_states)
            upserted += self.upsert_nodes(connection, write_set.upsert_nodes)
            upserted += self.upsert_edges(connection, write_set.upsert_edges)
            upserted += self.upsert_shard_edges(connection, write_set.upsert_edges)
            upserted += self.upsert_references(connection, write_set.upsert_references)
            upserted += self.upsert_shards(connection, write_set.upsert_shards)
            connection.execute(
                "INSERT INTO graph_generation VALUES(?, ?, datetime('now'), ?, ?)",
                (repo_id, generation, mode, json.dumps(metrics.to_dict(), sort_keys=True)),
            )
            connection.execute(
                "UPDATE repositories SET current_generation=? WHERE repo_id=?",
                (generation, repo_id),
            )
        deleted = (
            len(write_set.delete_edges) + len(write_set.delete_references)
            + len(write_set.delete_nodes) + len(write_set.delete_shards)
            + len(write_set.delete_files)
        )
        return {"deleted": deleted, "upserted": upserted}

    def replace_snapshot(
        self,
        *,
        repo_id: str,
        root: Path,
        generation: int,
        mode: str,
        files: list[dict],
        nodes: list[Node],
        edges: list[Edge],
        shards: list[Shard],
        raw_references: list[RawReference],
        metrics: Metrics,
    ) -> None:
        with self.transaction() as connection:
            connection.execute(
                "DELETE FROM edges WHERE COALESCE(json_extract(metadata, '$.layer'), 'code') != 'knowledge'"
            )
            connection.execute("DELETE FROM shard_edges")
            connection.execute("DELETE FROM raw_references")
            connection.execute(
                "DELETE FROM nodes WHERE COALESCE(json_extract(metadata, '$.layer'), 'code') != 'knowledge'"
            )
            connection.execute("DELETE FROM shards")
            connection.execute("DELETE FROM files")
            connection.execute("DELETE FROM file_state")
            connection.execute(
                """INSERT INTO repositories(repo_id, root_path, name, current_generation, metadata)
                   VALUES(?, ?, ?, ?, '{}')
                   ON CONFLICT(repo_id) DO UPDATE SET root_path=excluded.root_path,
                   name=excluded.name, current_generation=excluded.current_generation""",
                (repo_id, str(root), root.name, generation),
            )
            connection.executemany(
                "INSERT INTO files VALUES(?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        item["file_id"], repo_id, item["shard_id"], item["path"],
                        item["language"], item["source_hash"], generation,
                    )
                    for item in files
                ],
            )
            connection.executemany(
                "INSERT INTO file_state VALUES(?, ?, ?, ?)",
                [(item["file_id"], item["path"], item["source_hash"], generation) for item in files],
            )
            connection.executemany(
                "INSERT INTO nodes VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        node.id, node.kind, node.repo_id, node.shard_id, node.file_id,
                        node.name, node.qualified_name, node.language, node.start_line,
                        node.end_line, node.signature, node.source_hash, node.generation,
                        json.dumps(node.metadata, sort_keys=True),
                    )
                    for node in nodes
                ],
            )
            connection.executemany(
                "INSERT INTO edges VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        edge.id, edge.src_id, edge.dst_id, edge.type, edge.provenance,
                        edge.confidence, edge.generation, json.dumps(edge.metadata, sort_keys=True),
                    )
                    for edge in edges
                ],
            )
            connection.executemany(
                "INSERT INTO shard_edges VALUES(?, ?, ?, ?, ?)",
                [
                    (
                        edge.id, edge.metadata["src_shard_id"], edge.metadata["dst_shard_id"],
                        edge.type, edge.metadata.get("raw_reference_id"),
                    )
                    for edge in edges
                    if edge.metadata.get("scope") == "boundary"
                    and edge.metadata.get("src_shard_id")
                    and edge.metadata.get("dst_shard_id")
                ],
            )
            connection.executemany(
                "INSERT INTO raw_references VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        reference.id, reference.repo_id, reference.file_id,
                        reference.owner_symbol_id, reference.raw_name,
                        reference.reference_type, reference.target_module,
                        reference.start_line, reference.end_line, reference.status,
                        json.dumps(reference.candidate_symbols), reference.resolved_symbol_id,
                        reference.resolution_strategy, reference.provenance,
                        reference.confidence, reference.generation,
                        json.dumps(reference.metadata, sort_keys=True),
                    )
                    for reference in raw_references
                ],
            )
            connection.executemany(
                "INSERT INTO shards VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        shard.shard_id, shard.repo_id, shard.path, shard.nodes_count,
                        shard.edges_count, json.dumps(shard.public_symbols),
                        shard.api_fingerprint, shard.generation, int(shard.boundary_dirty),
                    )
                    for shard in shards
                ],
            )
            connection.execute(
                "INSERT INTO graph_generation VALUES(?, ?, datetime('now'), ?, ?)",
                (repo_id, generation, mode, json.dumps(metrics.to_dict(), sort_keys=True)),
            )

    def rows(self, sql: str, params: tuple = ()) -> list[dict]:
        return [dict(row) for row in self.connection.execute(sql, params).fetchall()]

    def row(self, sql: str, params: tuple = ()) -> dict | None:
        result = self.connection.execute(sql, params).fetchone()
        return dict(result) if result else None


def decode_row(row: dict) -> dict:
    result = dict(row)
    for key in ("metadata", "public_symbols", "metrics", "candidate_symbols",
                "candidate_targets"):
        if key in result and isinstance(result[key], str):
            result[key] = json.loads(result[key])
    return result


@dataclass
class LocalWriteSet:
    """TI-03/TI-04 (W2): explicit targeted-write diff set.

    The caller (`_compute_local_write_set` in incremental.py) supplies every
    delete/upsert id set; `apply_local_update` never re-derives graph
    semantics (frozen contract TI_W2_IMPLEMENTATION_CONTRACT.md §5).
    """

    delete_files: set[str] = field(default_factory=set)        # file_id
    delete_nodes: set[str] = field(default_factory=set)        # node id
    delete_edges: set[str] = field(default_factory=set)        # edge id
    delete_references: set[str] = field(default_factory=set)   # reference id
    delete_shards: set[str] = field(default_factory=set)       # shard_id
    upsert_files: list[dict] = field(default_factory=list)
    upsert_file_states: list[dict] = field(default_factory=list)
    upsert_nodes: list[Node] = field(default_factory=list)
    upsert_edges: list[Edge] = field(default_factory=list)
    upsert_references: list[RawReference] = field(default_factory=list)
    upsert_shards: list[Shard] = field(default_factory=list)

    def touched(self) -> int:
        return (
            len(self.delete_files) + len(self.delete_nodes)
            + len(self.delete_edges) + len(self.delete_references)
            + len(self.delete_shards)
            + len(self.upsert_files) + len(self.upsert_file_states)
            + len(self.upsert_nodes) + len(self.upsert_edges)
            + len(self.upsert_references) + len(self.upsert_shards)
        )
