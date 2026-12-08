"""Minimal Graph Suggest V1 -- a pure Candidate-level CONFIRM/REFUTE/DEFER evaluator.

The evaluator answers one bounded question: *how far do the facts already
attached to this candidate, together with the slice/trace context, support a
suggestion?* It does not decide whether a bug exists in the world, does not
query anything, and does not produce new facts. ``DEFER`` is the normal, safe
answer whenever the available evidence cannot carry a stronger verdict.

Contract (issue-pilot #180, frozen M01-M32):

* **CONFIRM** requires resolved identity, a citable positive fact, a
  supporting citation (``source_evidence`` or a real ``evidence_id``), an
  acceptable slice (absent, ``ok``, or non-critical ``partial``), no decisive
  uncertain fact, and no complete refutation.
* **REFUTE** consumes *only* explicit elimination records supplied by the
  caller (today: ``query_result["coverage"]["disqualified_evidence"]``). A
  record is complete only when its reason is on the V1 whitelist, its
  provenance is direct (``graph:`` / ``declared:``), its identity matches the
  candidate exactly (``anchor`` or ``discriminator``), it names a real
  negation id (``negated_by_fact_id`` when absent/None falls back to the
  record's ``anchor``), and its ``span`` parses. Missing evidence, empty /
  unsupported / inexact answers, partial refutations, untrusted provenance and
  support/refutation conflicts all become ``DEFER`` -- never ``REFUTE``.
  Trace steps contribute only ``refs`` / limitation labels, never a verdict.
* **DEFER** covers everything else and carries one stable reason token.

Purity: this module imports only the standard library, performs no I/O, runs no
query, and holds no storage/model/IR dependency. It never mutates its inputs.
Adding it is additive: deleting this file (and its test/doc) restores the
baseline with no migration.

Public surface:

* :func:`evaluate_candidate`
* :func:`evaluate_batch`
* :func:`evaluate_query_result`
* :func:`extract_refutations`
* internal ``_scan_refutations`` (not part of ``__all__``)
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping
from typing import Any

SUGGEST_VERSION = "v1"

CONFIRM = "CONFIRM"
REFUTE = "REFUTE"
DEFER = "DEFER"

DECISION_CONFIRMED = "confirmed_by_supporting_facts"
DECISION_REFUTED = "refuted_by_positive_counter_evidence"

DEFER_MISSING_EVIDENCE = "defer_missing_evidence"
DEFER_EMPTY = "defer_empty"
DEFER_UNSUPPORTED = "defer_unsupported"
DEFER_INEXACT_IDENTITY = "defer_inexact_identity"
DEFER_UNRESOLVED_IDENTITY = "defer_unresolved_identity"
DEFER_CONFLICTING_EVIDENCE = "defer_conflicting_evidence"
DEFER_PARTIAL_REFUTATION = "defer_partial_refutation"
DEFER_STALE = "defer_stale"
DEFER_UNTRUSTED_SOURCE = "defer_untrusted_source"
DEFER_CRITICAL_PATH_TRUNCATED = "defer_critical_path_truncated"
DEFER_NO_POSITIVE_SUPPORT = "defer_no_positive_support"
DEFER_CANDIDATE_NOT_IN_SLICE = "defer_candidate_not_in_slice"

DEFER_REASONS = (
    DEFER_MISSING_EVIDENCE,
    DEFER_EMPTY,
    DEFER_UNSUPPORTED,
    DEFER_INEXACT_IDENTITY,
    DEFER_UNRESOLVED_IDENTITY,
    DEFER_CONFLICTING_EVIDENCE,
    DEFER_PARTIAL_REFUTATION,
    DEFER_STALE,
    DEFER_UNTRUSTED_SOURCE,
    DEFER_CRITICAL_PATH_TRUNCATED,
    DEFER_NO_POSITIVE_SUPPORT,
    DEFER_CANDIDATE_NOT_IN_SLICE,
)

# The V1 whitelist: an elimination reason that may express a *complete*
# refutation, and the refutation type it carries. Reasons outside this table
# are ignored (they never construct a refutation).
REFUTATION_TYPE_BY_REASON = {
    "GUARDED": "condition_contradiction",
    "INTERVENING_DEF": "condition_contradiction",
    "CALL_INTERVENING_DEF": "condition_contradiction",
    "PATH_DISJOINT": "control_flow_infeasible",
    "CALL_PATH_DISJOINT": "control_flow_infeasible",
    "BRANCHED_BEFORE_USE": "control_flow_infeasible",
    "MEMBER_MISMATCH": "identity_contradiction",
    "CALL_MEMBER_MISMATCH": "identity_contradiction",
    "USE_IS_RELEASE": "condition_contradiction",
    "USE_READS_POINTER_VALUE": "condition_contradiction",
    "STORAGE_OWNER": "resource_lifetime_contradiction",
    "STORAGE_OWNER_FUNCTION_STATIC": "resource_lifetime_contradiction",
    "PAIR_CALLER_OWNS": "resource_lifetime_contradiction",
    "DECLARED_CONSUMES": "resource_lifetime_contradiction",
    "INFERRED_CONSUMES": "resource_lifetime_contradiction",
    "RAII_WRAPPER_TYPE": "resource_lifetime_contradiction",
    "RETURN_TRANSFER": "resource_lifetime_contradiction",
    "ESCAPE_RETURN": "resource_lifetime_contradiction",
    "ESCAPE_TO_SHARED": "resource_lifetime_contradiction",
}

TRUSTED_PROVENANCE_PREFIXES = ("graph:", "declared:")
PARTIAL_PROVENANCE_PREFIX = "inferred:"

SLICE_STATUS_OK = "ok"
SLICE_STATUS_PARTIAL = "partial"
SLICE_STATUS_ABSENT = "absent"
SLICE_STATUS_EMPTY = "empty"
SLICE_STATUS_UNSUPPORTED = "unsupported_only"
SLICE_STATUS_STALE = "stale"
SLICE_STATUS_FAILED = "failed"
SLICE_STATUS_NOT_BUILT = "not_built"
SLICE_STATUS_TIMEOUT = "timeout"

_ACCEPTED_SLICE_STATUSES = {
    SLICE_STATUS_OK,
    SLICE_STATUS_PARTIAL,
    SLICE_STATUS_ABSENT,
    SLICE_STATUS_EMPTY,
    SLICE_STATUS_UNSUPPORTED,
    SLICE_STATUS_STALE,
    SLICE_STATUS_FAILED,
    SLICE_STATUS_NOT_BUILT,
    SLICE_STATUS_TIMEOUT,
}

_IDENTITY_RESOLVED = "resolved"
_IDENTITY_AMBIGUOUS = "ambiguous"
_IDENTITY_UNRESOLVED = "unresolved"

_REJECT_PARTIAL = "partial_refutation"
_REJECT_UNTRUSTED = "untrusted_source"

_SPAN_RE = re.compile(r"^(?P<path>[^:]+):(?P<start>\d+)-(?P<end>\d+)$")


class CandidateSuggestError(Exception):
    """A fail-closed input error (never a verdict).

    ``code`` is one of the stable error tokens exercised by M29:
    ``invalid_candidate``, ``invalid_slice``, ``invalid_refutation``,
    ``invalid_query_result``, ``invalid_trace`` or ``unsupported_version``.
    """

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


# ---------------------------------------------------------------------------
# Input access / validation
# ---------------------------------------------------------------------------


def _field(source: Any, name: str, default: Any = None) -> Any:
    if isinstance(source, Mapping):
        return source.get(name, default)
    return getattr(source, name, default)


def _require_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CandidateSuggestError("invalid_candidate", f"{field} must be a non-empty string")
    return value


def _sequence(value: Any, field: str, *, allow_none: bool = True) -> tuple:
    if value is None and allow_none:
        return ()
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise CandidateSuggestError("invalid_candidate", f"{field} must be a list")
    return tuple(value)


def _candidate_view(candidate: Any) -> dict[str, Any]:
    """Validate the five required fields and return a read-only view."""
    if candidate is None or isinstance(candidate, (str, bytes)):
        raise CandidateSuggestError("invalid_candidate", "candidate must be an object")
    if not isinstance(candidate, Mapping) and not hasattr(candidate, "defect_key"):
        raise CandidateSuggestError("invalid_candidate", "candidate must expose defect_key")

    defect_key = _require_text(_field(candidate, "defect_key"), "defect_key")
    anchor = _require_text(_field(candidate, "anchor"), "anchor")
    discriminator = _require_text(_field(candidate, "discriminator"), "discriminator")
    resolution_status = _require_text(_field(candidate, "resolution_status"), "resolution_status")
    if resolution_status not in (_IDENTITY_RESOLVED, _IDENTITY_AMBIGUOUS, _IDENTITY_UNRESOLVED):
        raise CandidateSuggestError(
            "invalid_candidate", f"unknown resolution_status: {resolution_status!r}")

    facts = _sequence(_field(candidate, "facts"), "facts")
    uncertain = _sequence(_field(candidate, "uncertain_facts", ()), "uncertain_facts")
    missing = _sequence(_field(candidate, "missing_evidence", ()), "missing_evidence")
    citations = _sequence(_field(candidate, "source_evidence", ()), "source_evidence")
    for name, values in (("facts", facts), ("uncertain_facts", uncertain)):
        for item in values:
            if not isinstance(item, Mapping):
                raise CandidateSuggestError("invalid_candidate", f"{name} entries must be mappings")

    evidence_id = _field(candidate, "evidence_id", "")
    if evidence_id is None:
        evidence_id = ""
    if not isinstance(evidence_id, str):
        raise CandidateSuggestError("invalid_candidate", "evidence_id must be a string")

    return {
        "defect_key": defect_key,
        "anchor": anchor,
        "discriminator": discriminator,
        "resolution_status": resolution_status,
        "facts": facts,
        "uncertain_facts": uncertain,
        "missing_evidence": tuple(str(value) for value in missing),
        "source_evidence": tuple(str(value) for value in citations),
        "evidence_id": evidence_id.strip(),
    }


def _candidate_id(view: Mapping[str, Any]) -> tuple[str, bool]:
    evidence_id = str(view["evidence_id"] or "")
    if evidence_id:
        return evidence_id, False
    seed = "\x00".join((view["defect_key"], view["anchor"], view["discriminator"]))
    return "cs:" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24], True


def _validate_version(suggest_version: Any) -> str:
    if suggest_version != SUGGEST_VERSION:
        raise CandidateSuggestError(
            "unsupported_version",
            f"only {SUGGEST_VERSION!r} is supported, got {suggest_version!r}")
    return SUGGEST_VERSION


# ---------------------------------------------------------------------------
# Slice context
# ---------------------------------------------------------------------------


def _slice_context(slice_value: Any, candidate_id: str) -> dict[str, Any] | None:
    """Validate the slice and project the facts the verdict is allowed to read.

    Returns ``None`` when no slice was supplied. The returned mapping carries:

    * ``coverage_status`` -- ``absent`` or the slice's own coverage status;
    * ``blocking_reason`` -- a DEFER reason that blocks both CONFIRM and
      REFUTE (empty / unsupported / stale / failed / not_built / timeout /
      critical truncation);
    * ``candidate_reason`` -- a CONFIRM-only DEFER reason from
      ``candidate_coverage`` (candidate missing / omitted / truncated);
    * ``limitations`` / ``slice_id``.
    """
    if slice_value is None:
        return None
    if not isinstance(slice_value, Mapping):
        raise CandidateSuggestError("invalid_slice", "slice_value must be a mapping")
    coverage = slice_value.get("coverage")
    if not isinstance(coverage, Mapping):
        raise CandidateSuggestError("invalid_slice", "slice coverage must be a mapping")
    status = coverage.get("status")
    if not isinstance(status, str) or status not in _ACCEPTED_SLICE_STATUSES:
        raise CandidateSuggestError("invalid_slice", f"unknown slice coverage status: {status!r}")

    candidate_coverage = slice_value.get("candidate_coverage", {})
    if not isinstance(candidate_coverage, Mapping):
        raise CandidateSuggestError("invalid_slice", "candidate_coverage must be a mapping")
    truncation = slice_value.get("truncation", {})
    if not isinstance(truncation, Mapping):
        raise CandidateSuggestError("invalid_slice", "truncation must be a mapping")
    limitations = slice_value.get("limitations", ())
    if not isinstance(limitations, (list, tuple)) or any(
            not isinstance(value, str) for value in limitations):
        raise CandidateSuggestError("invalid_slice", "limitations must be a list of strings")
    slice_id = slice_value.get("slice_id")
    if slice_id is not None and not isinstance(slice_id, str):
        raise CandidateSuggestError("invalid_slice", "slice_id must be a string")

    blocking: str | None = None
    if status == SLICE_STATUS_EMPTY:
        blocking = DEFER_EMPTY
    elif status == SLICE_STATUS_UNSUPPORTED:
        blocking = DEFER_UNSUPPORTED
    elif status in (SLICE_STATUS_STALE, SLICE_STATUS_FAILED,
                    SLICE_STATUS_NOT_BUILT, SLICE_STATUS_TIMEOUT):
        blocking = DEFER_STALE
    elif bool(truncation.get("critical_path_truncated")):
        blocking = DEFER_CRITICAL_PATH_TRUNCATED

    candidate_reason: str | None = None
    if status not in (SLICE_STATUS_ABSENT, SLICE_STATUS_EMPTY,
                      SLICE_STATUS_UNSUPPORTED, SLICE_STATUS_STALE,
                      SLICE_STATUS_FAILED, SLICE_STATUS_NOT_BUILT,
                      SLICE_STATUS_TIMEOUT) and candidate_coverage:
        entry = candidate_coverage.get(candidate_id)
        if entry is None:
            candidate_reason = DEFER_CANDIDATE_NOT_IN_SLICE
        elif not isinstance(entry, Mapping):
            raise CandidateSuggestError("invalid_slice", "candidate_coverage entries must be mappings")
        else:
            entry_status = entry.get("status")
            if entry_status == "ok":
                if bool(entry.get("critical_path_truncated")):
                    candidate_reason = DEFER_CRITICAL_PATH_TRUNCATED
            elif entry_status in ("omitted", "absent"):
                candidate_reason = DEFER_CANDIDATE_NOT_IN_SLICE
            elif entry_status == "truncated":
                candidate_reason = DEFER_CRITICAL_PATH_TRUNCATED
            else:
                raise CandidateSuggestError(
                    "invalid_slice", f"unknown candidate_coverage status: {entry_status!r}")

    return {
        "coverage_status": SLICE_STATUS_ABSENT if status == SLICE_STATUS_ABSENT else status,
        "blocking_reason": blocking,
        "candidate_reason": candidate_reason,
        "limitations": tuple(limitations),
        "slice_id": slice_id,
    }


# ---------------------------------------------------------------------------
# Refutations
# ---------------------------------------------------------------------------


def _parse_span(value: Any) -> dict[str, Any] | None:
    if isinstance(value, Mapping):
        path = value.get("path") or value.get("relative_path") or value.get("file")
        start = value.get("start_line", value.get("line"))
        end = value.get("end_line", start)
        if not isinstance(path, str) or not path.strip():
            return None
        try:
            start_i, end_i = int(start), int(end)
        except (TypeError, ValueError):
            return None
        if start_i <= 0 or end_i < start_i:
            return None
        return {"path": path, "start_line": start_i, "end_line": end_i}
    if not isinstance(value, str):
        return None
    match = _SPAN_RE.match(value.strip())
    if not match:
        return None
    start_i, end_i = int(match.group("start")), int(match.group("end"))
    if start_i <= 0 or end_i < start_i:
        return None
    return {"path": match.group("path"), "start_line": start_i, "end_line": end_i}


def _provenance_class(provenance: Any) -> str:
    if not isinstance(provenance, str) or not provenance.strip():
        return _REJECT_UNTRUSTED
    if provenance.startswith(TRUSTED_PROVENANCE_PREFIXES):
        return "trusted"
    if provenance.startswith(PARTIAL_PROVENANCE_PREFIX):
        return _REJECT_PARTIAL
    return _REJECT_UNTRUSTED


def _identity_matches(view: Mapping[str, Any], record: Mapping[str, Any]) -> bool:
    record_defect_key = record.get("defect_key")
    if not isinstance(record_defect_key, str) or not record_defect_key:
        return False
    if record_defect_key != view["defect_key"]:
        return False
    anchor = record.get("anchor")
    discriminator = record.get("discriminator")
    return (
        (isinstance(anchor, str) and anchor and anchor == view["anchor"])
        or (isinstance(discriminator, str) and discriminator
            and discriminator == view["discriminator"])
    )


def _negation_id(record: Mapping[str, Any]) -> Any:
    """The real negating event: explicit override, else the record anchor.

    Only an absent/None ``negated_by_fact_id`` falls back; an explicit empty or
    non-string value is invalid and must not silently use the anchor.
    """
    if "negated_by_fact_id" not in record or record.get("negated_by_fact_id") is None:
        return record.get("anchor")
    return record.get("negated_by_fact_id")


def _normalized_refutation(record: Mapping[str, Any], refutation_type: str,
                           span: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "reason": str(record.get("reason") or ""),
        "refutation_type": refutation_type,
        "provenance": str(record.get("provenance") or ""),
        "negated_by_fact_id": str(_negation_id(record) or ""),
        "defect_key": str(record.get("defect_key") or ""),
        "anchor": str(record.get("anchor") or ""),
        "discriminator": str(record.get("discriminator") or ""),
        "subject": str(record.get("subject") or ""),
        "subject_identity": str(record.get("subject_identity") or ""),
        "method": str(record.get("method") or ""),
        "detail": str(record.get("detail") or ""),
        "span": dict(span),
    }


def _classify_record(view: Mapping[str, Any], record: Mapping[str, Any]) -> tuple:
    """Classify one identity-matched record.

    Returns ``("complete", normalized, None)``,
    ``("rejected", None, _REJECT_PARTIAL)`` or
    ``("rejected", None, _REJECT_UNTRUSTED)``.
    """
    reason = record.get("reason")
    refutation_type = REFUTATION_TYPE_BY_REASON.get(reason) if isinstance(reason, str) else None
    if refutation_type is None:
        return "ignored", None, None

    provenance_class = _provenance_class(record.get("provenance"))
    # Existing elimination records identify the negating event through
    # ``anchor``; ``negated_by_fact_id`` is only an optional override.
    negated_by = _negation_id(record)
    anchor = record.get("anchor")
    span = _parse_span(record.get("span"))
    complete_fields = (
        isinstance(negated_by, str) and bool(negated_by.strip())
        and isinstance(anchor, str) and bool(anchor.strip())
        and span is not None
    )
    if not complete_fields or provenance_class == _REJECT_PARTIAL:
        return "rejected", None, _REJECT_PARTIAL
    if provenance_class == _REJECT_UNTRUSTED:
        return "rejected", None, _REJECT_UNTRUSTED
    return "complete", _normalized_refutation(record, refutation_type, span), None


def _scan_refutations(candidate: Any, records: Iterable[Any]) -> tuple[list[dict], list[dict]]:
    """Scan explicit elimination records for this candidate.

    Returns ``(refutations, rejected_matches)``:

    * ``refutations`` -- normalized complete refutations (stable schema);
    * ``rejected_matches`` -- identity-matched records that could not be
      trusted, each carrying ``rejection_reason`` (``partial_refutation`` or
      ``untrusted_source``). They are never returned as refuting facts, but
      they force ``DEFER``.

    Records whose identity does not match, or whose reason is outside the V1
    whitelist, are ignored entirely -- they are not refutations and not
    partial matches.
    """
    view = _candidate_view(candidate)
    if records is None:
        return [], []
    if isinstance(records, (str, bytes)) or not isinstance(records, Iterable):
        raise CandidateSuggestError("invalid_refutation", "refutation_records must be iterable")
    complete: list[dict] = []
    rejected: list[dict] = []
    for record in records:
        if not isinstance(record, Mapping):
            raise CandidateSuggestError("invalid_refutation", "refutation records must be mappings")
        if not _identity_matches(view, record):
            continue
        state, normalized, rejection = _classify_record(view, record)
        if state == "complete" and normalized is not None:
            complete.append(normalized)
        elif state == "rejected":
            rejected.append(_normalized_refutation(
                record, REFUTATION_TYPE_BY_REASON.get(str(record.get("reason")), ""),
                _parse_span(record.get("span")) or {"path": "", "start_line": 0, "end_line": 0})
                | {"rejection_reason": rejection})
    return complete, rejected


def extract_refutations(candidate: Any, records: Iterable[Any]) -> list[dict]:
    """Return only the complete refutations for ``candidate``."""
    complete, _ = _scan_refutations(candidate, records)
    return complete


# ---------------------------------------------------------------------------
# Supporting facts / trace
# ---------------------------------------------------------------------------


def _fact_reference(fact: Mapping[str, Any]) -> str:
    for key in ("point", "fact_id", "event_id", "source_fact_id"):
        value = fact.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def _fact_is_citable(fact: Mapping[str, Any]) -> bool:
    if _fact_reference(fact):
        return True
    source = fact.get("source")
    if isinstance(source, str) and source.strip():
        return True
    file = fact.get("file") or fact.get("relative_path")
    line = fact.get("line") or fact.get("start_line")
    return isinstance(file, str) and bool(file.strip()) and bool(line)


def _supporting_facts(view: Mapping[str, Any]) -> list[dict]:
    return [dict(fact) for fact in view["facts"] if _fact_is_citable(fact)]


def _has_decisive_uncertainty(view: Mapping[str, Any]) -> bool:
    return any(bool(fact.get("decisive")) for fact in view["uncertain_facts"])


def _trace_context(trace: Any) -> tuple[list[str], list[str]]:
    if trace is None:
        return [], []
    if isinstance(trace, Mapping):
        items = [trace]
    elif isinstance(trace, (list, tuple)):
        items = list(trace)
    else:
        raise CandidateSuggestError("invalid_trace", "trace must be a mapping or a list")

    references: list[str] = []
    limitations: list[str] = []
    for item in items:
        if isinstance(item, str):
            if item.strip():
                references.append(item)
            continue
        if not isinstance(item, Mapping):
            raise CandidateSuggestError("invalid_trace", "trace entries must be mappings or strings")
        declared_refs = item.get("evidence_references")
        if declared_refs is not None:
            if isinstance(declared_refs, (str, bytes)) or not isinstance(declared_refs, (list, tuple)):
                raise CandidateSuggestError("invalid_trace", "trace references must be a list")
            references.extend(str(value) for value in declared_refs if str(value).strip())
        step_refs = item.get("refs")
        if step_refs is not None:
            if isinstance(step_refs, (str, bytes)) or not isinstance(step_refs, (list, tuple)):
                raise CandidateSuggestError("invalid_trace", "trace refs must be a list")
            if item.get("ground") == "fact":
                references.extend(str(value) for value in step_refs if str(value).strip())
        for key in ("event_id", "point", "fact_id", "access_id"):
            value = item.get(key)
            if isinstance(value, str) and value.strip():
                references.append(value)
        item_limits = item.get("limitations") or ()
        if isinstance(item_limits, (str, bytes)) or not isinstance(item_limits, (list, tuple)):
            raise CandidateSuggestError("invalid_trace", "trace limitations must be a list")
        limitations.extend(str(value) for value in item_limits if str(value).strip())
        label = item.get("label")
        if (item.get("ground") == "limitation"
                or item.get("step_type") == "limitation"):
            if isinstance(label, str) and label.strip():
                limitations.append(label)
    return references, limitations


# ---------------------------------------------------------------------------
# Output assembly
# ---------------------------------------------------------------------------


def _dedupe(values: Iterable[str]) -> list[str]:
    seen: dict[str, None] = {}
    for value in values:
        if value and value not in seen:
            seen[value] = None
    return list(seen)


def _result(view: Mapping[str, Any], candidate_id: str, synthetic: bool,
            verdict: str, reason: str, *, slice_ctx: dict | None,
            supporting: list[dict], refutations: list[dict],
            references: Iterable[str], limitations: Iterable[str]) -> dict[str, Any]:
    return {
        "candidate_id": candidate_id,
        "candidate_id_synthetic": synthetic,
        "verdict": verdict,
        "supporting_facts": supporting,
        "refuting_facts": refutations,
        "evidence_references": _dedupe(references),
        "coverage_status": (slice_ctx or {}).get("coverage_status", SLICE_STATUS_ABSENT),
        "limitations": _dedupe(limitations),
        "decision_reason": reason,
        "slice_id": (slice_ctx or {}).get("slice_id"),
    }


def _slice_limitations(slice_ctx: dict | None) -> list[str]:
    if slice_ctx is None:
        return ["slice_absent"]
    values = list(slice_ctx["limitations"])
    if slice_ctx["coverage_status"] == SLICE_STATUS_ABSENT:
        values.append("slice_absent")
    if slice_ctx["blocking_reason"] == DEFER_CRITICAL_PATH_TRUNCATED:
        values.append("critical_path_truncated")
    return values


# ---------------------------------------------------------------------------
# Public evaluators
# ---------------------------------------------------------------------------


def evaluate_candidate(candidate: Any, slice_value: Any = None, *, trace: Any = None,
                       refutation_records: Iterable[Any] = (),
                       suggest_version: str = SUGGEST_VERSION) -> dict[str, Any]:
    """Evaluate one candidate against its facts, slice, trace and refutations.

    The return shape is stable (M28); failures raise
    :class:`CandidateSuggestError` instead of returning a half-filled dict
    (M03/M29).
    """
    _validate_version(suggest_version)
    view = _candidate_view(candidate)
    candidate_id, synthetic = _candidate_id(view)
    slice_ctx = _slice_context(slice_value, candidate_id)
    trace_refs, trace_limits = _trace_context(trace)
    supporting = _supporting_facts(view)
    refutations, rejected = _scan_refutations(candidate, refutation_records)

    refs = list(view["source_evidence"])
    if view["evidence_id"] and not synthetic:
        refs.append(view["evidence_id"])
    refs.extend(ref for fact in supporting for ref in [_fact_reference(fact)] if ref)
    refs.extend(ref["negated_by_fact_id"] for ref in refutations)
    refs.extend(trace_refs)
    limitations = _slice_limitations(slice_ctx) + list(view["missing_evidence"]) + trace_limits

    partial = any(item.get("rejection_reason") == _REJECT_PARTIAL for item in rejected)
    untrusted = any(item.get("rejection_reason") == _REJECT_UNTRUSTED for item in rejected)
    if partial:
        limitations.append("partial_refutation_ignored")
    if untrusted:
        limitations.append("untrusted_refutation_ignored")
    if supporting and refutations:
        limitations.append("support_refutation_conflict")

    def defer(reason: str) -> dict[str, Any]:
        return _result(view, candidate_id, synthetic, DEFER, reason,
                       slice_ctx=slice_ctx, supporting=supporting,
                       refutations=refutations, references=refs, limitations=limitations)

    if slice_ctx is not None and slice_ctx["blocking_reason"]:
        return defer(slice_ctx["blocking_reason"])
    if view["resolution_status"] == _IDENTITY_UNRESOLVED:
        return defer(DEFER_UNRESOLVED_IDENTITY)

    if supporting and refutations:
        return defer(DEFER_CONFLICTING_EVIDENCE)
    if partial:
        return defer(DEFER_PARTIAL_REFUTATION)
    if untrusted:
        return defer(DEFER_UNTRUSTED_SOURCE)
    if refutations and not supporting:
        return _result(view, candidate_id, synthetic, REFUTE, DECISION_REFUTED,
                       slice_ctx=slice_ctx, supporting=supporting,
                       refutations=refutations, references=refs, limitations=limitations)

    if supporting:
        if slice_ctx is not None and slice_ctx["candidate_reason"]:
            return defer(slice_ctx["candidate_reason"])
        if view["resolution_status"] == _IDENTITY_AMBIGUOUS:
            return defer(DEFER_INEXACT_IDENTITY)
        if _has_decisive_uncertainty(view):
            limitations.append("decisive_uncertain_fact")
            return defer(DEFER_MISSING_EVIDENCE)
        cited = bool(view["source_evidence"]) or bool(
            view["evidence_id"] and not synthetic)
        if not cited:
            return defer(DEFER_NO_POSITIVE_SUPPORT)
        return _result(view, candidate_id, synthetic, CONFIRM, DECISION_CONFIRMED,
                       slice_ctx=slice_ctx, supporting=supporting,
                       refutations=refutations, references=refs, limitations=limitations)

    if view["missing_evidence"]:
        return defer(DEFER_MISSING_EVIDENCE)
    if view["resolution_status"] == _IDENTITY_AMBIGUOUS:
        return defer(DEFER_INEXACT_IDENTITY)
    if _has_decisive_uncertainty(view):
        limitations.append("decisive_uncertain_fact")
        return defer(DEFER_MISSING_EVIDENCE)
    return defer(DEFER_NO_POSITIVE_SUPPORT)


def evaluate_batch(candidates: Iterable[Any], slice_value: Any = None, *,
                   trace: Any = None, refutation_records: Iterable[Any] = (),
                   suggest_version: str = SUGGEST_VERSION) -> list[dict[str, Any]]:
    """Evaluate candidates in input order with one shared slice/trace/records."""
    _validate_version(suggest_version)
    if candidates is None or isinstance(candidates, (str, bytes)) or not isinstance(candidates, Iterable):
        raise CandidateSuggestError("invalid_candidate", "candidates must be iterable")
    return [
        evaluate_candidate(candidate, slice_value, trace=trace,
                           refutation_records=refutation_records,
                           suggest_version=suggest_version)
        for candidate in candidates
    ]


def evaluate_query_result(query_result: Any, slice_value: Any = None, *, trace: Any = None,
                          refutation_records: Iterable[Any] | None = None,
                          suggest_version: str = SUGGEST_VERSION) -> list[dict[str, Any]]:
    """Evaluate every candidate in a ``query_defect_candidates`` result.

    When ``refutation_records`` is not supplied, the explicit elimination
    records are read from ``query_result["coverage"]["disqualified_evidence"]``
    -- the only refutation source V1 is allowed to consume. No query is run.
    """
    _validate_version(suggest_version)
    if not isinstance(query_result, Mapping):
        raise CandidateSuggestError("invalid_query_result", "query_result must be a mapping")
    candidates = query_result.get("candidates")
    if candidates is None:
        candidates = ()
    if isinstance(candidates, (str, bytes)) or not isinstance(candidates, (list, tuple)):
        raise CandidateSuggestError("invalid_query_result", "candidates must be a list")
    if refutation_records is None:
        coverage = query_result.get("coverage") or {}
        if not isinstance(coverage, Mapping):
            raise CandidateSuggestError("invalid_query_result", "coverage must be a mapping")
        records = coverage.get("disqualified_evidence") or ()
        if isinstance(records, (str, bytes)) or not isinstance(records, (list, tuple)):
            raise CandidateSuggestError(
                "invalid_query_result", "disqualified_evidence must be a list")
        refutation_records = records
    return evaluate_batch(candidates, slice_value, trace=trace,
                          refutation_records=refutation_records,
                          suggest_version=suggest_version)


__all__ = [
    "CONFIRM",
    "DEFER",
    "REFUTE",
    "DECISION_CONFIRMED",
    "DECISION_REFUTED",
    "DEFER_REASONS",
    "REFUTATION_TYPE_BY_REASON",
    "SUGGEST_VERSION",
    "CandidateSuggestError",
    "evaluate_batch",
    "evaluate_candidate",
    "evaluate_query_result",
    "extract_refutations",
]
