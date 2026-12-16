"""Additive IR projection for execution-query envelopes (Issue #199 / B4).

The canonical execution-query envelope is attached verbatim under the optional
top-level ``execution`` block.  Standard IR V1/V2 blocks stay minimal and
empty: execution relations are never promoted into CALLS, candidates stay
candidates, and the exact query status/provenance lives in ``execution``.
"""
from __future__ import annotations

import copy
from typing import Any, Mapping

from . import ir, ir_v2

_V1_BUNDLE_STATUS = {
    "ready": "ok",
    "built_empty": "empty",
    "stale": "stale",
    "not_built": "not_built",
    "disabled": "not_built",
    "unavailable": "failed",
    "failed": "failed",
}

_V2_INPUT_STATUS = {
    "ready": "available",
    "built_empty": "empty",
    "stale": "stale",
    "not_built": "not_built",
    "disabled": "not_built",
    "unavailable": "failed",
    "failed": "failed",
}


def _context(run_context: Mapping[str, Any] | None) -> dict[str, str]:
    ctx = run_context if isinstance(run_context, Mapping) else {}

    def value(name: str) -> str:
        raw = ctx.get(name)
        if raw is None or str(raw) == "":
            return ir.NOT_RECORDED
        return raw if isinstance(raw, str) else str(raw)

    return {
        "code_revision": value("code_revision"),
        "engine_version": value("engine_version"),
        "db_snapshot_identity": value("db_snapshot_identity"),
    }


def _limitations(envelope: Mapping[str, Any]) -> list[str]:
    result: list[str] = []
    status = str(envelope.get("status") or "failed")
    if status != "ready":
        result.append(f"execution_query_status:{status}")
    for item in envelope.get("limitations") or ():
        if isinstance(item, str) and item and item not in result:
            result.append(item)
    return result


def execution_to_ir_v1(
    envelope: Mapping[str, Any], *, run_context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if not isinstance(envelope, Mapping):
        raise TypeError("execution envelope must be a mapping")
    status = str(envelope.get("status") or "failed")
    selector = dict(envelope.get("selector") or {})
    context = _context(run_context)
    reason = envelope.get("reason")
    return {
        "ir_schema_version": ir.IR_SCHEMA_VERSION,
        "bundle_status": _V1_BUNDLE_STATUS.get(status, "failed"),
        "run": {
            "code_revision": context["code_revision"],
            "engine_version": context["engine_version"],
            "db_snapshot_identity": context["db_snapshot_identity"],
            "source_schema_version": "execution-query-v1",
            "contract_version": "execution-query-contract-v1",
            "projection_version": "execution-query-projection-v1",
            "adapter_version": "execution-query-ir-v1",
            "core_adapter_version": "",
            "projector_version": ir.PROJECTOR_VERSION,
            "query_params": {"selector": selector},
            "error": reason if status in ("failed", "unavailable") else None,
            "reason": reason,
        },
        "candidates": [],
        "claims": [],
        "facts": [],
        "relations": [],
        "locations": [],
        "provenance": [],
        "coverage": {
            "source_location": {
                "status": status,
                "matched": int((envelope.get("counts") or {}).get("matched") or 0),
                "total": int((envelope.get("counts") or {}).get("total") or 0),
            },
        },
        "limitations": _limitations(envelope),
        "source_envelope": {
            "execution_query_version": envelope.get("version"),
            "selector": selector,
            "status": status,
            "reason": reason,
            "asset": copy.deepcopy(envelope.get("asset")),
        },
        "execution": copy.deepcopy(dict(envelope)),
    }


def execution_to_ir_v2(
    envelope: Mapping[str, Any], *, run_context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if not isinstance(envelope, Mapping):
        raise TypeError("execution envelope must be a mapping")
    status = str(envelope.get("status") or "failed")
    selector = dict(envelope.get("selector") or {})
    record = {
        "defect_type": "execution_query",
        "file_path": selector.get("file") or selector.get("path_prefix") or "",
        "status": _V2_INPUT_STATUS.get(status, "failed"),
        "reason": envelope.get("reason"),
        "missing": {},
        "concurrency_context": {},
        "access_lockset": {},
        "call_relation": {},
        "deref_resolution": {},
        "baseline_bundle": None,
        "enable_deref": False,
        "error": None,
    }
    evidence = ir_v2.assemble_ir_v2(record, run_context=run_context)
    evidence["execution"] = copy.deepcopy(dict(envelope))
    for item in _limitations(envelope):
        if item not in evidence["limitations"]:
            evidence["limitations"].append(item)
    return evidence


__all__ = ["execution_to_ir_v1", "execution_to_ir_v2"]
