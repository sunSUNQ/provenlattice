"""B1: isolated execution-extension asset lifecycle (build/query switches).

The execution extension is a derived layer that will later hold command
execution call sites, constant definitions, script targets and candidate
sets (B2-B4). This module owns only the lifecycle contract:

- Build and query switches are independent and default OFF.
- Assets live in the existing ``analysis_nodes`` / ``analysis_edges`` tables
  under the reserved feature ``execution`` (no schema change, no separate DB)
  and are invisible to base graph queries and base row counts.
- The manifest lives in ``repositories.metadata["execution_extension"]`` and
  records repo_id, base generation, input version, counts and an integrity
  digest. Read paths fail closed on any repo/generation/version mismatch or
  asset tampering, and never trigger an implicit build.
- Publishing assets and the manifest happens in one SQLite transaction; a
  failed build writes nothing and leaves the base graph untouched.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from pathlib import Path

from .analysis import ANALYSIS_SCHEMA
from .storage import SQLiteStorage

EXECUTION_EXTENSION = "execution"
EXECUTION_FEATURE = "execution"
EXECUTION_SCHEMA_VERSION = 1
EXECUTION_INPUT_VERSION = 1
MANIFEST_KEY = "execution_extension"
SYNTHETIC_FILE_ID = "__execution__"

STATUS_DISABLED = "disabled"
STATUS_NOT_BUILT = "not_built"
STATUS_STALE = "stale"
STATUS_UNAVAILABLE = "unavailable"
STATUS_BUILT_EMPTY = "built_empty"
STATUS_READY = "ready"


class ExecutionAssetError(RuntimeError):
    """Invalid provider output or an un-publishable extension asset set."""


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _normalize_facts(facts, relations, repo_id: str) -> tuple[list[dict], list[dict]]:
    normalized_facts = []
    seen_facts = set()
    for index, raw in enumerate(facts or []):
        if not isinstance(raw, dict):
            raise ExecutionAssetError(f"fact[{index}] must be an object")
        fact_id = raw.get("id")
        kind = raw.get("kind")
        if not isinstance(fact_id, str) or not fact_id:
            raise ExecutionAssetError(f"fact[{index}] needs a non-empty string id")
        if not isinstance(kind, str) or not kind:
            raise ExecutionAssetError(f"fact[{index}] needs a non-empty string kind")
        if fact_id in seen_facts:
            raise ExecutionAssetError(f"duplicate fact id: {fact_id}")
        seen_facts.add(fact_id)
        try:
            payload = json.loads(_canonical({
                key: value for key, value in raw.items()
                if key not in {"id", "kind", "file", "line"}
            }))
        except (TypeError, ValueError) as error:
            raise ExecutionAssetError(f"fact[{index}] is not JSON-serializable: {error}")
        normalized_facts.append({
            "id": fact_id,
            "kind": kind,
            "file": raw.get("file"),
            "line": raw.get("line"),
            "payload": payload,
            "repo_id": repo_id,
        })
    normalized_facts.sort(key=lambda item: item["id"])

    normalized_relations = []
    seen_relations = set()
    for index, raw in enumerate(relations or []):
        if not isinstance(raw, dict):
            raise ExecutionAssetError(f"relation[{index}] must be an object")
        relation_id = raw.get("id")
        kind = raw.get("kind")
        src = raw.get("src")
        dst = raw.get("dst")
        if not isinstance(relation_id, str) or not relation_id:
            raise ExecutionAssetError(f"relation[{index}] needs a non-empty string id")
        if relation_id in seen_relations:
            raise ExecutionAssetError(f"duplicate relation id: {relation_id}")
        seen_relations.add(relation_id)
        if not isinstance(kind, str) or not kind or not isinstance(src, str) or not isinstance(dst, str):
            raise ExecutionAssetError(f"relation[{index}] needs kind/src/dst strings")
        try:
            payload = json.loads(_canonical({
                key: value for key, value in raw.items()
                if key not in {"id", "kind", "src", "dst", "file"}
            }))
        except (TypeError, ValueError) as error:
            raise ExecutionAssetError(f"relation[{index}] is not JSON-serializable: {error}")
        normalized_relations.append({
            "id": relation_id,
            "kind": kind,
            "src": src,
            "dst": dst,
            "file": raw.get("file"),
            "payload": payload,
            "repo_id": repo_id,
        })
    normalized_relations.sort(key=lambda item: item["id"])
    return normalized_facts, normalized_relations


def asset_digest(facts: list[dict], relations: list[dict]) -> str:
    content = {
        "facts": [
            {key: item[key] for key in ("id", "kind", "file", "line", "payload")}
            for item in facts
        ],
        "relations": [
            {key: item[key] for key in ("id", "kind", "src", "dst", "file", "payload")}
            for item in relations
        ],
    }
    return hashlib.sha256(_canonical(content).encode("utf-8")).hexdigest()


def collect_execution_assets(provider, root: Path, sources, parsed_files,
                             generation: int) -> tuple[list, list]:
    """Call an optional provider; the B1 default produces an empty asset set."""
    if provider is None:
        return [], []
    result = provider(root, sources, parsed_files, generation)
    if isinstance(result, dict):
        return result.get("facts") or [], result.get("relations") or []
    facts, relations = result
    return facts or [], relations or []


def _decode_metadata(raw) -> dict:
    if isinstance(raw, dict):
        return dict(raw)
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _file_ids(connection: sqlite3.Connection) -> dict[str, str]:
    try:
        return {
            row[0]: row[1]
            for row in connection.execute("SELECT path, file_id FROM files")
        }
    except sqlite3.Error:
        return {}


def publish_execution_assets(
    storage: SQLiteStorage,
    *,
    repo_id: str,
    generation: int,
    facts,
    relations,
    input_version: int = EXECUTION_INPUT_VERSION,
    update_mode: str = "full_rebuild",
    provider_cost_ms: float | None = None,
    started_at: float | None = None,
) -> dict:
    """Atomically publish extension facts + manifest; never touches base rows."""
    normalized_facts, normalized_relations = _normalize_facts(facts, relations, repo_id)
    digest = asset_digest(normalized_facts, normalized_relations)
    connection = storage.connection
    connection.executescript(ANALYSIS_SCHEMA)
    connection.commit()
    file_ids = _file_ids(connection)
    total_cost = (time.perf_counter() - started_at) * 1000 if started_at is not None else None
    manifest = {
        "extension": EXECUTION_EXTENSION,
        "schema_version": EXECUTION_SCHEMA_VERSION,
        "input_version": int(input_version),
        "repo_id": repo_id,
        "base_generation": int(generation),
        "status": "built",
        "fact_count": len(normalized_facts),
        "relation_count": len(normalized_relations),
        "asset_digest": digest,
        "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "update_mode": update_mode,
    }
    if provider_cost_ms is not None:
        manifest["provider_cost_ms"] = round(float(provider_cost_ms), 3)
    if total_cost is not None:
        manifest["total_cost_ms"] = round(float(total_cost), 3)
    with storage.transaction() as conn:
        conn.execute("DELETE FROM analysis_nodes WHERE feature=?", (EXECUTION_FEATURE,))
        conn.execute("DELETE FROM analysis_edges WHERE feature=?", (EXECUTION_FEATURE,))
        conn.executemany(
            "INSERT INTO analysis_nodes VALUES(?,?,?,?,?)",
            [
                (
                    item["id"],
                    file_ids.get(str(item.get("file") or ""), SYNTHETIC_FILE_ID),
                    EXECUTION_FEATURE,
                    item["kind"],
                    _canonical(item),
                )
                for item in normalized_facts
            ],
        )
        conn.executemany(
            "INSERT INTO analysis_edges VALUES(?,?,?,?,?,?,?)",
            [
                (
                    item["id"],
                    file_ids.get(str(item.get("file") or ""), SYNTHETIC_FILE_ID),
                    EXECUTION_FEATURE,
                    item["src"],
                    item["dst"],
                    item["kind"],
                    _canonical(item),
                )
                for item in normalized_relations
            ],
        )
        row = conn.execute(
            "SELECT metadata FROM repositories WHERE repo_id=?", (repo_id,)
        ).fetchone()
        if row is None:
            raise ExecutionAssetError("repository row is missing; build the base graph first")
        metadata = _decode_metadata(row[0])
        metadata[MANIFEST_KEY] = manifest
        conn.execute(
            "UPDATE repositories SET metadata=? WHERE repo_id=?",
            (_canonical(metadata), repo_id),
        )
    return {
        "status": STATUS_READY if (normalized_facts or normalized_relations) else STATUS_BUILT_EMPTY,
        "fact_count": len(normalized_facts),
        "relation_count": len(normalized_relations),
        "asset_digest": digest,
        "input_version": int(input_version),
        "base_generation": int(generation),
        "update_mode": update_mode,
        "manifest": manifest,
        "cost_ms": None if total_cost is None else round(total_cost, 3),
    }


def build_execution_assets(
    storage: SQLiteStorage,
    *,
    repo_id: str,
    root: Path,
    generation: int,
    provider=None,
    sources=(),
    parsed_files=None,
    input_version: int = EXECUTION_INPUT_VERSION,
    update_mode: str = "full_rebuild",
) -> dict:
    started = time.perf_counter()
    provider_started = time.perf_counter()
    facts, relations = collect_execution_assets(
        provider, root, sources, parsed_files or {}, generation)
    provider_cost_ms = (time.perf_counter() - provider_started) * 1000
    return publish_execution_assets(
        storage, repo_id=repo_id, generation=generation, facts=facts,
        relations=relations, input_version=input_version, update_mode=update_mode,
        provider_cost_ms=provider_cost_ms, started_at=started,
    )


def _read_manifest(connection: sqlite3.Connection) -> tuple[dict | None, dict | None]:
    try:
        row = connection.execute(
            "SELECT repo_id, current_generation, metadata FROM repositories LIMIT 1"
        ).fetchone()
    except sqlite3.Error:
        return None, None
    if row is None:
        return None, None
    metadata = _decode_metadata(row[2])
    manifest = metadata.get(MANIFEST_KEY)
    if not isinstance(manifest, dict):
        manifest = None
    return dict(row), manifest


def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def query_execution_assets(
    database: str | Path,
    *,
    enabled: bool = False,
    expected_input_version: int = EXECUTION_INPUT_VERSION,
) -> dict:
    """Read-only extension query with an independent, default-off switch.

    Never builds assets and never writes to the database.
    """
    base = {
        "enabled": bool(enabled),
        "status": STATUS_DISABLED,
        "reason": "query_switch_disabled",
        "facts": [],
        "relations": [],
        "counts": {"facts": 0, "relations": 0},
        "manifest": None,
        "freshness": {
            "expected_input_version": int(expected_input_version),
            "input_version": None,
            "base_generation": None,
            "current_generation": None,
        },
    }
    if not enabled:
        return base
    path = Path(database).resolve()
    if not path.exists():
        base.update(status=STATUS_NOT_BUILT, reason="database_missing")
        return base
    try:
        connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error:
        base.update(status=STATUS_UNAVAILABLE, reason="database_unreadable")
        return base
    try:
        connection.row_factory = sqlite3.Row
        repository, manifest = _read_manifest(connection)
        if repository is None:
            base.update(status=STATUS_NOT_BUILT, reason="repository_missing")
            return base
        current_generation = int(repository["current_generation"])
        base["freshness"]["current_generation"] = current_generation
        if manifest is None:
            base.update(status=STATUS_NOT_BUILT, reason="manifest_missing")
            return base
        base["manifest"] = manifest
        base["freshness"].update(
            input_version=manifest.get("input_version"),
            base_generation=manifest.get("base_generation"),
        )
        if manifest.get("repo_id") != repository["repo_id"]:
            base.update(status=STATUS_UNAVAILABLE, reason="repository_mismatch")
            return base
        if manifest.get("extension") != EXECUTION_EXTENSION or \
                manifest.get("schema_version") != EXECUTION_SCHEMA_VERSION:
            base.update(status=STATUS_UNAVAILABLE, reason="manifest_incompatible")
            return base
        if int(manifest.get("input_version") or 0) != int(expected_input_version):
            base.update(status=STATUS_STALE, reason="input_version_mismatch")
            return base
        if int(manifest.get("base_generation") or 0) != current_generation:
            base.update(status=STATUS_STALE, reason="generation_mismatch")
            return base
        if not (_table_exists(connection, "analysis_nodes")
                and _table_exists(connection, "analysis_edges")):
            base.update(status=STATUS_UNAVAILABLE, reason="asset_tables_missing")
            return base
        facts = []
        relations = []
        for row in connection.execute(
            "SELECT payload FROM analysis_nodes WHERE feature=? ORDER BY analysis_node_id",
            (EXECUTION_FEATURE,),
        ):
            try:
                stored = json.loads(row[0])
            except (TypeError, ValueError):
                base.update(status=STATUS_UNAVAILABLE, reason="asset_payload_corrupt")
                return base
            if stored.get("repo_id") != repository["repo_id"]:
                base.update(status=STATUS_UNAVAILABLE, reason="asset_repository_mismatch")
                return base
            facts.append({key: stored.get(key) for key in ("id", "kind", "file", "line", "payload")})
        for row in connection.execute(
            "SELECT payload FROM analysis_edges WHERE feature=? ORDER BY analysis_edge_id",
            (EXECUTION_FEATURE,),
        ):
            try:
                stored = json.loads(row[0])
            except (TypeError, ValueError):
                base.update(status=STATUS_UNAVAILABLE, reason="asset_payload_corrupt")
                return base
            if stored.get("repo_id") != repository["repo_id"]:
                base.update(status=STATUS_UNAVAILABLE, reason="asset_repository_mismatch")
                return base
            relations.append({
                key: stored.get(key) for key in ("id", "kind", "src", "dst", "file", "payload")
            })
        if (len(facts) != int(manifest.get("fact_count", -1))
                or len(relations) != int(manifest.get("relation_count", -1))
                or asset_digest(facts, relations) != manifest.get("asset_digest")):
            base.update(status=STATUS_UNAVAILABLE, reason="asset_integrity_mismatch")
            return base
        base.update(
            status=STATUS_READY if (facts or relations) else STATUS_BUILT_EMPTY,
            reason=None,
            facts=facts,
            relations=relations,
            counts={"facts": len(facts), "relations": len(relations)},
        )
        return base
    finally:
        connection.close()


def execution_assets_status(
    database: str | Path,
    *,
    enabled: bool = False,
    expected_input_version: int = EXECUTION_INPUT_VERSION,
) -> dict:
    """Status-only view (same contract, facts/relations elided)."""
    result = query_execution_assets(
        database, enabled=enabled, expected_input_version=expected_input_version)
    result.pop("facts", None)
    result.pop("relations", None)
    return result
