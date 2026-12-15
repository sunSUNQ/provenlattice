"""B4: unified read-only query surface for execution-extension assets.

This module is the single composition layer over the B1 asset contract and the
B2/B3 execution facts.  All public entry points (CLI, GraphQuery, Fact Slice,
Evidence IR and the Agent/Skill facade) delegate here so status, provenance,
line numbers and three-state target evidence stay consistent.

The query is opt-in (``enabled=False`` by default) and never builds assets or
mutates the database.  A disabled query never opens SQLite.  An enabled query
reads only the same-generation extension through
:func:`provenlattice.execution_assets.query_execution_assets` and preserves its
freshness/status; zero matches never mask a missing, stale or corrupt asset set.
"""
from __future__ import annotations

import json
from pathlib import Path

from .execution_assets import EXECUTION_INPUT_VERSION, query_execution_assets

EXECUTION_QUERY_VERSION = "execution-query-v1"
STATUS_DISABLED = "disabled"
STATUS_NOT_BUILT = "not_built"
STATUS_STALE = "stale"
STATUS_UNAVAILABLE = "unavailable"
STATUS_BUILT_EMPTY = "built_empty"
STATUS_READY = "ready"
STATUS_FAILED = "failed"

ASSET_STATUSES = (
    STATUS_DISABLED, STATUS_NOT_BUILT, STATUS_STALE,
    STATUS_UNAVAILABLE, STATUS_BUILT_EMPTY, STATUS_READY,
)
TARGET_STATUSES = ("resolved", "candidate", "unresolved")
_FILTER_KEYS = ("file", "path_prefix", "line", "status", "site")


def _selector(*, file=None, path_prefix=None, line=None, status=None, site=None) -> dict:
    return {"file": file, "path_prefix": path_prefix, "line": line,
            "status": status, "site": site}


def _base_envelope(
    *,
    enabled: bool,
    status: str,
    reason: str | None,
    selector: dict,
    expected_input_version: int,
    freshness: dict | None = None,
    asset: dict | None = None,
    relations: list | None = None,
    limitations: list[str] | None = None,
) -> dict:
    freshness = freshness if isinstance(freshness, dict) else {}
    normalized_freshness = {
        "expected_input_version": freshness.get(
            "expected_input_version", int(expected_input_version)),
        "input_version": freshness.get("input_version"),
        "base_generation": freshness.get("base_generation"),
        "current_generation": freshness.get("current_generation"),
    }
    return {
        "version": EXECUTION_QUERY_VERSION,
        "enabled": bool(enabled),
        "status": status,
        "reason": reason,
        "selector": dict(selector),
        "counts": {
            "total": 0, "matched": 0, "returned": 0,
            "resolved": 0, "candidate": 0, "unresolved": 0,
        },
        "entries": [],
        "relations": list(relations or []),
        "pagination": {"offset": 0, "limit": None, "returned": 0, "truncated": False},
        "freshness": normalized_freshness,
        "asset": asset,
        "limitations": list(limitations or []),
    }


def _asset_summary(manifest) -> dict | None:
    if not isinstance(manifest, dict):
        return None
    keys = (
        "extension", "schema_version", "input_version", "base_generation",
        "status", "fact_count", "relation_count", "asset_digest", "update_mode",
    )
    return {key: manifest.get(key) for key in keys if key in manifest}


def _validate_filters(*, file, path_prefix, line, status, site, limit, offset):
    for name, value in (("file", file), ("path_prefix", path_prefix),
                        ("site", site)):
        if value is not None and (not isinstance(value, str) or not value):
            return f"invalid_{name}"
    if line is not None and (
            isinstance(line, bool) or not isinstance(line, int) or line < 1):
        return "invalid_line"
    if status is not None and status not in TARGET_STATUSES:
        return "invalid_status"
    if limit is not None and (
            isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
        return "invalid_limit"
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        return "invalid_offset"
    return None


def _source_dict(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    return {
        "file": raw.get("file") if isinstance(raw.get("file"), str) else "",
        "line": raw.get("line") if isinstance(raw.get("line"), int)
        and not isinstance(raw.get("line"), bool) else 0,
        "name": raw.get("name") if isinstance(raw.get("name"), str) else "",
        "kind": raw.get("kind") if isinstance(raw.get("kind"), str) else "",
        "expression": raw.get("expression")
        if isinstance(raw.get("expression"), str) else "",
    }


def _normalize_arguments(raw_arguments) -> tuple[list[dict], list[dict]]:
    arguments = []
    definition_sources = []
    seen = set()
    if not isinstance(raw_arguments, list):
        return arguments, definition_sources
    for index, raw in enumerate(raw_arguments):
        if not isinstance(raw, dict):
            continue
        sources = []
        for source_raw in raw.get("sources") or []:
            source = _source_dict(source_raw)
            if source is None:
                continue
            sources.append(source)
            key = json.dumps(source, sort_keys=True, ensure_ascii=False)
            if key not in seen:
                seen.add(key)
                definition_sources.append(source)
        argument_index = raw.get("index")
        if isinstance(argument_index, bool) or not isinstance(argument_index, int):
            argument_index = index
        value = raw.get("value")
        arguments.append({
            "index": argument_index,
            "value": value if isinstance(value, str) else None,
            "reason": raw.get("reason") if isinstance(raw.get("reason"), str) else None,
            "sources": sources,
        })
    return arguments, definition_sources


def _normalize_target(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    path, language, match = raw.get("path"), raw.get("language"), raw.get("match")
    if not all(isinstance(value, str) and value for value in (path, language, match)):
        return None
    return {"path": path, "language": language, "match": match}


def _normalize_targets(raw) -> list[dict]:
    targets = []
    if not isinstance(raw, list):
        return targets
    for item in raw:
        target = _normalize_target(item)
        if target is not None:
            targets.append(target)
    targets.sort(key=lambda item: (item["path"], item["language"], item["match"]))
    return targets


def _build_entries(asset_result: dict) -> list[dict]:
    manifest = asset_result.get("manifest")
    manifest = manifest if isinstance(manifest, dict) else {}
    asset_evidence = {
        "asset_digest": manifest.get("asset_digest"),
        "input_version": manifest.get("input_version"),
        "base_generation": manifest.get("base_generation"),
        "schema_version": manifest.get("schema_version"),
    }
    sites = []
    resolutions = {}
    for fact in asset_result.get("facts") or []:
        if not isinstance(fact, dict):
            continue
        payload = fact.get("payload")
        payload = payload if isinstance(payload, dict) else {}
        if fact.get("kind") == "call_site":
            sites.append((fact, payload))
        elif fact.get("kind") == "target_resolution":
            site_id = payload.get("site")
            if isinstance(site_id, str) and site_id:
                resolutions[site_id] = (fact, payload)

    entries = []
    for fact, payload in sites:
        site_id = str(fact.get("id") or "")
        resolution_fact, resolution = resolutions.get(site_id, (None, {}))
        arguments, definition_sources = _normalize_arguments(payload.get("arguments"))
        status = resolution.get("status")
        reason = resolution.get("reason")
        if resolution_fact is None:
            status, reason = "unresolved", "target_resolution_missing"
        elif status not in TARGET_STATUSES:
            status, reason = "unresolved", "invalid_target_status"
        elif status == "resolved":
            reason = None
        elif not isinstance(reason, str) or not reason:
            reason = "unspecified"
        target = _normalize_target(resolution.get("target")) if status == "resolved" else None
        targets = _normalize_targets(resolution.get("targets"))
        if status == "resolved" and target is None:
            status, reason = "unresolved", "invalid_target"
            targets = []
        if status == "candidate" and not targets:
            status, reason = "unresolved", "empty_candidate_set"
        path_evidence = resolution.get("evidence")
        path_evidence = path_evidence if isinstance(path_evidence, dict) else {}
        command = path_evidence.get("command")
        if not isinstance(command, str):
            values = [argument["value"] for argument in arguments]
            command = (" ".join(values) if values and all(
                isinstance(value, str) for value in values) else None)
        column = payload.get("column")
        if isinstance(column, bool) or not isinstance(column, int):
            column = None
        file = fact.get("file") if isinstance(fact.get("file"), str) else None
        line = fact.get("line")
        if isinstance(line, bool) or not isinstance(line, int):
            line = None
        resolution_id = resolution_fact.get("id") if resolution_fact else None
        entries.append({
            "fact_id": site_id,
            "kind": "call_site",
            "file": file,
            "line": line,
            "column": column,
            "language": payload.get("language"),
            "exec_api": payload.get("exec_api"),
            "status": status,
            "reason": reason if status != "resolved" else None,
            "interpreter": resolution.get("interpreter"),
            "command": command,
            "arguments": arguments,
            "definition_sources": definition_sources,
            "target": target,
            "targets": targets,
            "evidence": {
                "call_site": {
                    "fact_id": site_id,
                    "file": file,
                    "line": line,
                    "column": column,
                    "language": payload.get("language"),
                    "exec_api": payload.get("exec_api"),
                    "boundary_reason": payload.get("boundary_reason"),
                },
                "target_resolution": {
                    "fact_id": resolution_id,
                    "status": status,
                    "reason": reason if status != "resolved" else None,
                    "interpreter": resolution.get("interpreter"),
                    "script": resolution.get("script"),
                    "path_basis": path_evidence.get("path_basis"),
                    "cwd_verified": bool(path_evidence.get("cwd_verified")),
                    "command": command,
                },
                "asset": dict(asset_evidence),
            },
        })
    entries.sort(key=lambda item: (
        item.get("file") or "", item.get("line") or 0,
        item.get("column") or 0, item.get("fact_id") or ""))
    return entries


def _matches(entry: dict, *, file, path_prefix, line, status, site) -> bool:
    if file is not None and entry.get("file") != file:
        return False
    if path_prefix is not None:
        prefix = path_prefix.replace("\\", "/").strip("/")
        if prefix and prefix != ".":
            entry_file = str(entry.get("file") or "")
            if entry_file != prefix and not entry_file.startswith(prefix + "/"):
                return False
    if line is not None and entry.get("line") != line:
        return False
    if status is not None and entry.get("status") != status:
        return False
    if site is not None and entry.get("fact_id") != site:
        return False
    return True


def _result_counts(entries: list[dict], returned: int) -> dict:
    counts = {
        "total": len(entries), "matched": len(entries), "returned": returned,
        "resolved": 0, "candidate": 0, "unresolved": 0,
    }
    for entry in entries:
        status = entry.get("status")
        if status in TARGET_STATUSES:
            counts[status] += 1
    return counts


def query_execution(
    database: str | Path,
    *,
    enabled: bool = False,
    file: str | None = None,
    path_prefix: str | None = None,
    line: int | None = None,
    status: str | None = None,
    site: str | None = None,
    limit: int | None = None,
    offset: int = 0,
    expected_input_version: int = EXECUTION_INPUT_VERSION,
) -> dict:
    """Read execution facts with an explicit, default-off switch.

    ``enabled=False`` never opens the database and returns ``disabled``.
    ``enabled=True`` reads only same-generation assets.  Filters apply to
    joined call-site/target-resolution entries; when the assets are built but
    the filter matches nothing, ``status`` stays ``ready`` and ``counts`` shows
    ``matched=0`` (never silently ``built_empty``/``not_built``).
    """
    selector = _selector(file=file, path_prefix=path_prefix, line=line,
                         status=status, site=site)
    if not enabled:
        return _base_envelope(
            enabled=False, status=STATUS_DISABLED, reason="query_switch_disabled",
            selector=selector, expected_input_version=expected_input_version,
            limitations=["query_switch_disabled"])

    problem = _validate_filters(
        file=file, path_prefix=path_prefix, line=line, status=status,
        site=site, limit=limit, offset=offset)
    if problem is not None:
        return _base_envelope(
            enabled=True, status=STATUS_FAILED, reason=problem,
            selector=selector, expected_input_version=expected_input_version,
            limitations=[problem])

    try:
        asset_result = query_execution_assets(
            database, enabled=True, expected_input_version=expected_input_version)
    except Exception as error:  # noqa: BLE001 - fail-closed query envelope
        return _base_envelope(
            enabled=True, status=STATUS_FAILED, reason="execution_query_failed",
            selector=selector, expected_input_version=expected_input_version,
            limitations=["execution_query_failed", type(error).__name__])

    asset_status = asset_result.get("status")
    if asset_status not in ASSET_STATUSES or asset_status == STATUS_DISABLED:
        return _base_envelope(
            enabled=True, status=STATUS_FAILED, reason="invalid_asset_status",
            selector=selector, expected_input_version=expected_input_version,
            freshness=asset_result.get("freshness"),
            asset=_asset_summary(asset_result.get("manifest")),
            relations=asset_result.get("relations"),
            limitations=["invalid_asset_status"])

    manifest = asset_result.get("manifest")
    relations = asset_result.get("relations")
    relations = relations if isinstance(relations, list) else []
    if asset_status not in (STATUS_READY, STATUS_BUILT_EMPTY):
        envelope = _base_envelope(
            enabled=True, status=asset_status,
            reason=asset_result.get("reason"),
            selector=selector, expected_input_version=expected_input_version,
            freshness=asset_result.get("freshness"),
            asset=_asset_summary(manifest), relations=relations,
            limitations=[str(asset_status)])
        if envelope["reason"]:
            envelope["limitations"].append(str(envelope["reason"]))
        return envelope

    entries = _build_entries(asset_result)
    filtered = [entry for entry in entries if _matches(
        entry, file=file, path_prefix=path_prefix, line=line,
        status=status, site=site)]
    page = filtered[offset:] if limit is None else filtered[offset:offset + limit]
    truncated = (offset + len(page)) < len(filtered)
    counts = _result_counts(filtered, len(page))
    counts["total"] = len(entries)
    limitations = []
    if asset_status == STATUS_BUILT_EMPTY:
        limitations.append("execution_built_empty")
    elif not filtered and entries:
        limitations.append("no_matching_execution_sites")
    if truncated:
        limitations.append("result_truncated")
    for entry in page:
        if entry["status"] == "unresolved" and entry["reason"] == "target_resolution_missing":
            if "target_resolution_missing" not in limitations:
                limitations.append("target_resolution_missing")
    return {
        "version": EXECUTION_QUERY_VERSION,
        "enabled": True,
        "status": asset_status,
        "reason": None,
        "selector": selector,
        "counts": counts,
        "entries": page,
        "relations": list(relations),
        "pagination": {
            "offset": offset, "limit": limit, "returned": len(page),
            "truncated": truncated,
        },
        "freshness": {
            "expected_input_version": int(expected_input_version),
            "input_version": (asset_result.get("freshness") or {}).get("input_version",
                (manifest or {}).get("input_version") if isinstance(manifest, dict) else None),
            "base_generation": (asset_result.get("freshness") or {}).get("base_generation",
                (manifest or {}).get("base_generation") if isinstance(manifest, dict) else None),
            "current_generation": (asset_result.get("freshness") or {}).get("current_generation"),
        },
        "asset": _asset_summary(manifest),
        "limitations": limitations,
    }


def invalid_execution_envelope(reason: str) -> dict:
    """Failed canonical envelope for facade-level validation errors."""
    return _base_envelope(
        enabled=True, status=STATUS_FAILED, reason=reason,
        selector=_selector(), expected_input_version=EXECUTION_INPUT_VERSION,
        limitations=[reason])


def execution_query_to_dict(value: dict) -> dict:
    """Return a JSON-safe copy (used by adapters/tests)."""
    return json.loads(json.dumps(value, sort_keys=True, ensure_ascii=False))


__all__ = [
    "ASSET_STATUSES",
    "EXECUTION_QUERY_VERSION",
    "STATUS_BUILT_EMPTY",
    "STATUS_DISABLED",
    "STATUS_FAILED",
    "STATUS_NOT_BUILT",
    "STATUS_READY",
    "STATUS_STALE",
    "STATUS_UNAVAILABLE",
    "TARGET_STATUSES",
    "invalid_execution_envelope",
    "query_execution",
]
