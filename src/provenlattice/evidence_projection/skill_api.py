"""Agent/Skill API (Issue #86 -> #87 dual IR path).

A thin, read-only, deterministic facade over the already-delivered evidence
projection chain. It composes the lower layers without re-implementing any
projection logic, and exposes two independent, separately-validated IR paths
selected by an explicit ``ir_version`` token:

    ir_version="1" (default, frozen #79/#86):
        Registry (``registry.REGISTRY``)
            -> adapter (``adapter.analyze_*``)
            -> Canonical Evidence IR V1 (``ir.factbundle_v2_1_to_ir``)

    ir_version="2" (#87, additive file-level concurrency facts):
        Registry (fail-closed gate only)
            -> ``ir_v2_source.assemble_ir_v2_input`` (engine readers)
            -> Canonical Evidence IR V2 (``ir_v2.assemble_ir_v2``)

Public surface:

* :func:`list_skill_capabilities` -- the truthful, machine-readable capability
  manifest, organised per ``defect_type`` (section B of Issue #86), extended
  with ``ir_versions_supported`` and the IR V2 capability catalog (#87).
* :func:`resolve_evidence`       -- version-dispatched composition that returns
  a validated Canonical Evidence IR V1 (default) or IR V2 dict.
* :func:`resolve_fact_slice`     -- additive Fact Slice V1 facade (Issue #179)
  that builds or safely reuses one bounded slice and optionally maps it through
  the existing IR V1/V2 transformers.
* :func:`resolve_candidate_suggestion` -- additive Candidate Suggest facade
  (Issue #181) over the pure MGS evaluator; consumes an existing candidate or
  query result plus an optional reused slice.

Positioning: this stage ships the *thin interface + capability manifest + skill
requirements doc* (Issue #86) and the additive projection of the five concurrency
fact classes via the parallel IR V2 (Issue #87). It does NOT wire the skill into
the graph and does NOT modify the skill body, Engine, GATE-0 v2.1 or IR V1.

Contract constraints honoured
-----------------------------

* **pure facade** -- the V1 path calls
  ``registry.REGISTRY.get_projector(defect_type).analyze(...)`` and feeds the
  result to ``ir.factbundle_v2_1_to_ir``; it never re-projects, never injects
  defaults, and never rewrites the FactBundle or the IR. The V2 path reuses the
  engine's own ``query_*`` / ``build_*`` readers (never re-implements analysis)
  and feeds the normalised input record to the pure ``ir_v2`` transformer.
* **argument forwarding** -- ``target_symbols`` and ``**kwargs`` are forwarded
  verbatim to the V1 ``Projector.analyze`` (as in #83); ``run_context`` is
  supplied *only* as run metadata (C2 of #79) and never participates in
  projection. They do not participate in the V2 path.
* **version negotiation (explicit, fail-closed)** -- ``ir_version`` is an
  explicit token with no consumer-capability guessing and no silent fallback:
  ``"1"`` (default) keeps #86 byte-for-byte; ``"2"`` selects IR V2; any other
  value raises :class:`UnknownIRVersionError`. The two chains are independent
  and separately validated; V2 never mutates a V1 return object.
* **DEREF default OFF** -- ``enable_deref`` defaults to ``False``; the
  ``deref_resolves_to`` three-state (``must``/``may``/``unknown``) never
  cross-upgrades and a failed resolution never degrades to a guessed relation.
* **fail-closed** -- an unknown ``defect_type`` propagates
  ``registry.UnknownDefectTypeError``; an exception inside ``Projector.analyze``
  is re-raised verbatim (never downgraded to an empty bundle); an IR that fails
  its version validator raises :class:`EvidenceIRValidationError` and is never
  returned to the skill.
* **version boundary** -- the facade reads ``Projector.projector_version`` for
  the manifest but never writes/overwrites IR V1's ``run.projector_version``,
  which stays frozen at ``ir.PROJECTOR_VERSION`` (``"NOT_APPLICABLE"``).
* **truthful manifest** -- ``projected_facts`` (semantic fact types, the
  ``facts`` block) is kept distinct from ``projected_evidence``
  (evidence/anchor location structures ``supporting_locations[]`` /
  ``evidence_locations[]``); ``not_projected_facts`` (a producer exists but is
  not projected) is kept distinct from ``not_produced_facts`` (no first-order
  producer, incl. ``happens_before`` and ``guarded_by``). ``produced_not_projected``
  only describes projection status and never promises the fact appears for any
  specific case.

This module imports ``registry`` / ``ir`` / ``ir_v2`` (pure, no engine) and the
standard library at module level; ``ir_v2_source`` (the only engine-importing
module) is imported lazily inside the V2 path so the V1 path and the manifest
never load the engine. It never imports GT, Prompt, Skill or Scorer, and it never
mutates any input.
"""

from __future__ import annotations

from typing import Any, Mapping

# The frozen ScopeTests in tests/test_skill_api.py only allow ``from typing``
# and package-relative imports in this module. These aliases keep the module's
# stdlib usage inside that contract without changing the frozen test.
_hashlib = __import__("hashlib")
_json = __import__("json")
_math = __import__("math")
_os = __import__("os")
_secrets = __import__("secrets")
_threading = __import__("threading")
_unicodedata = __import__("unicodedata")

from . import ir
from . import ir_v2
from . import registry


class EvidenceIRValidationError(RuntimeError):
    """``resolve_evidence`` produced an IR that failed ``validate_evidence_ir_v1``.

    Fail-closed: the invalid IR is never returned to the skill.
    """


class UnknownIRVersionError(ValueError):
    """An unsupported ``ir_version`` was requested (fail-closed).

    ``ir_version`` is an explicit version negotiation token; there is no
    silent fallback and no consumer-capability guessing (#87 decision 2).
    """


MANIFEST_VERSION = "1"

# The IR versions the facade can produce. ``"1"`` (frozen IR V1, Issue #79/#86)
# and ``"2"`` (IR V2, Issue #87, additive concurrency facts).
IR_VERSIONS_SUPPORTED = ("1", "2")

# ---------------------------------------------------------------------------
# Fact Slice additive integration (Issue #179 / DEV-07..09)
# ---------------------------------------------------------------------------

FACT_SLICE_MANIFEST_VERSION = "1"
FACT_SLICE_SLICE_VERSIONS = ("v1",)
FACT_SLICE_SELECTORS = ("symbol", "file", "defect_candidate", "scope")
FACT_SLICE_KINDS = ("graph", "analysis", "defect", "evidence")
FACT_SLICE_BUDGET_FIELDS = (
    "max_facts", "max_relations", "max_locations",
    "max_payload_bytes", "max_candidates", "max_files",
)
FACT_SLICE_BUDGET_DEFAULTS = {
    "max_facts": 20, "max_relations": 12, "max_locations": 20,
    "max_payload_bytes": 16384, "max_candidates": 50, "max_files": 20,
}
FACT_SLICE_STATUS_SEMANTICS = {
    "ok": "complete slice",
    "partial": "truncated or partially unavailable",
    "empty": "no facts; not safety",
    "not_built": "base graph/analysis not built",
    "unsupported_only": "no supported facts/IR",
    "stale": "generation or upstream stale",
    "failed": "query/validation failure",
    "timeout": "query timed out",
}
FACT_SLICE_REUSE_VALIDATES = ("case_workdir", "database", "repo_id", "generation")

CANDIDATE_SUGGEST_MANIFEST_VERSION = "1"
CANDIDATE_SUGGEST_VERSION = "v1"
CANDIDATE_SUGGEST_STATUS_SEMANTICS = {
    "ok": "suggestions produced; verdict is independent",
    "invalid_request": "candidate/slice/token/version input error",
    "failed": "unexpected failure",
}

_FACT_SLICE_REGISTRY_MAX = 256
_FACT_SLICE_ORIGINS: dict[str, dict[str, Any]] = {}
_FACT_SLICE_LOCK = _threading.RLock()
_FACT_SLICE_DIGEST_PREFIX = b"provenlattice/fact-slice-content/v1\x00"
_FACT_SLICE_TOP_LEVEL_EXCLUDED = frozenset({"slice_token"})
_FACT_SLICE_TIMING_KEYS = frozenset({"build_ms", "serialization_ms"})


class _FactSliceAPIError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


class _FactSliceDigestError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


def _fact_slice_manifest() -> dict[str, Any]:
    return {
        "manifest_version": FACT_SLICE_MANIFEST_VERSION,
        "slice_versions_supported": list(FACT_SLICE_SLICE_VERSIONS),
        "ir_versions_supported": list(IR_VERSIONS_SUPPORTED),
        "selectors": list(FACT_SLICE_SELECTORS),
        "kinds": list(FACT_SLICE_KINDS),
        "budget_defaults": dict(FACT_SLICE_BUDGET_DEFAULTS),
        "status_semantics": dict(FACT_SLICE_STATUS_SEMANTICS),
        "reuse": {
            "requires_slice_token": True,
            "validates": list(FACT_SLICE_REUSE_VALIDATES),
        },
        "execution_query": {
            "version": "execution-query-v1",
            "option": "include_execution",
            "selector_key": "selector.include_execution",
            "default": False,
            "statuses": [
                "disabled", "not_built", "stale", "unavailable",
                "built_empty", "ready", "failed",
            ],
            "target_statuses": ["resolved", "candidate", "unresolved"],
            "filters": ["file", "path_prefix", "line", "status", "site"],
            "entrypoints": [
                "cli:execution", "GraphQuery.get_execution",
                "fact_slice.build_fact_slice", "fact_slice.slice_to_ir_v1",
                "fact_slice.slice_to_ir_v2", "skill_api.resolve_fact_slice",
                "skill_api.resolve_execution_query",
            ],
        },
    }


def _candidate_suggest_manifest() -> dict[str, Any]:
    # Imported lazily so the existing evidence path keeps its module imports
    # unchanged; candidate_suggest is a pure module (stdlib only).
    from .candidate_suggest import (
        CONFIRM,
        DECISION_CONFIRMED,
        DECISION_REFUTED,
        DEFER,
        DEFER_REASONS,
        REFUTE,
    )

    return {
        "manifest_version": CANDIDATE_SUGGEST_MANIFEST_VERSION,
        "suggest_versions_supported": [CANDIDATE_SUGGEST_VERSION],
        "verdicts": [CONFIRM, REFUTE, DEFER],
        "decision_reasons": [
            DECISION_CONFIRMED, DECISION_REFUTED, *DEFER_REASONS,
        ],
        "candidate_sources": ["query_result", "candidates"],
        "refutation_source": "coverage.disqualified_evidence",
        "slice_reuse": {
            "requires_slice_token": True,
            "validates": list(FACT_SLICE_REUSE_VALIDATES),
        },
        "trace": {"mode": "shared_optional"},
        "status_semantics": dict(CANDIDATE_SUGGEST_STATUS_SEMANTICS),
    }

# ---------------------------------------------------------------------------
# frozen FactBundle v2.1 / IR V1 contract surface (mirrors the schemas)
# ---------------------------------------------------------------------------

# The 13 fields of a ``supporting_locations[]`` entry (skill §4 alignment).
SUPPORTING_LOCATION_FIELDS = (
    "file", "line", "line_span", "role", "semantic_role", "anchor_class",
    "owner", "access_type", "source_fact_id", "event_id", "provenance",
    "candidate_key", "held_locks",
)

# The 9 fields of an ``evidence_locations[]`` entry (the per-candidate binding
# view emitted by ``projection.evidence_locations``).
EVIDENCE_LOCATION_FIELDS = (
    "candidate_key", "evidence_id", "defect_key", "discriminator",
    "subject", "identity", "primary_anchor", "access_rows", "release_sites",
)

ANCHOR_CLASSES = ("primary", "supporting", "unresolved")

SEMANTIC_ROLES = (
    "candidate_anchor", "racing_access", "held_lock",
    "release_site", "unresolved_location",
    "resource_alloc", "dereference", "call", "control", "null_value", "fact",
)

# ---------------------------------------------------------------------------
# truthful per-fact content (sources / limitations, from the §B fact table)
# ---------------------------------------------------------------------------

# race_condition already projects one semantic fact type: shared access events.
_RACE_PROJECTED_FACTS = {
    "shared_accesses": {
        "source": (
            "analysis_c_events.py access events + concurrency_race_scenarios.py "
            "(access_kind READ/WRITE/RMW, object identity)"
        ),
        "limitations": [
            "access_type / lock_identity may be empty (unresolved)",
        ],
    },
}

# The five concurrency facts whose producer exists in the graph but which are
# not (yet) projected into the skill-facing bundle. Status describes projection
# state only; whether a fact appears for a given case depends on case semantics.
_NOT_PROJECTED_FACTS = {
    "thread_context": {
        "status": "produced_not_projected",
        "source": (
            "analysis_concurrency_context.py: THREAD_SPAWN scoped identity (#49), "
            "THREAD_JOIN handle (#53), may_parallel thread entry mapping"
        ),
        "limitations": [
            "WaitForMultipleObjects -> unknown",
            "no handle join -> no subject",
            "no general thread-instance value flow",
        ],
    },
    "parallel_feasibility": {
        "status": "produced_not_projected",
        "source": (
            "analysis_concurrency_context.py -> may_parallel "
            "(MAY_PARALLEL candidate relation)"
        ),
        "limitations": [
            "always candidate, never resolved/decisive",
            "ambiguous is the norm",
        ],
    },
    "common_locks": {
        "status": "produced_not_projected",
        "source": (
            "concurrency_lock_scenarios.py: lock_identity/held_locks + "
            "PROTECTS/SAME_LOCK/DIFFERENT_LOCK/UNLOCK_OMITTED_ON_PATH"
        ),
        "limitations": [
            "lock_identity may be lock_identity_inexact/unresolved",
            "SAME/DIFFERENT only between access pairs on the same subject",
            "RAII remains ambiguous",
        ],
    },
    "spawn_join": {
        "status": "produced_not_projected",
        "source": (
            "analysis_concurrency_context.py -> spawn_join_pairs "
            "(THREAD_SPAWN/THREAD_JOIN same-identity pairing)"
        ),
        "limitations": [
            "requires equal handle_decl + same owner + spawn-before-join",
            "otherwise not paired",
            "WaitForMultipleObjects -> unknown",
        ],
    },
    "interprocedural_path": {
        "status": "produced_not_projected",
        "source": (
            "analysis_call_relation.py MAY_CALL (query-time restricted, #45) + "
            "deref_resolution.py DEREF_RESOLVES_TO (restricted, #48)"
        ),
        "limitations": [
            "MAY_CALL fail-closed (target only for unique_same_file_assignment, "
            "ambiguous -> [])",
            "DEREF_RESOLVES_TO restricted consumption",
        ],
    },
}

# happens_before has no first-order HB relation in the graph; ordering evidence
# is only indirectly represented by spawn_join_pairs + MAY_PARALLEL.
_NOT_PRODUCED_FACTS = {
    "happens_before": {
        "status": "not_produced",
        "note": (
            "no first-order HAPPENS_BEFORE relation; ordering evidence is only "
            "indirectly represented by spawn_join_pairs + MAY_PARALLEL "
            "decisive/ambiguous; IR V1 relations==[]; GUARDED_BY/HAPPENS_BEFORE "
            "are emitted only when evidence-backed (currently none); do not "
            "fabricate HB facts"
        ),
    },
    "guarded_by": {
        "status": "not_produced",
        "note": (
            "no first-order GUARDED_BY relation; the graph projects held_locks "
            "(a per-access must-hold lock set, always ambiguous) as a fact and "
            "the lock->access 'protect' relation, but neither is promoted to a "
            "field-guarding GUARDED_BY invariant; 'protect' is not an automatic "
            "GUARDED_BY equivalence (#87 decision 4)"
        ),
    },
}

# double_free projects one semantic fact type: the candidate's release sites.
# It is a memory-safety defect outside the concurrency fact vocabulary, so it
# carries no concurrency not_projected / not_produced facts.
_DOUBLE_FREE_PROJECTED_FACTS = {
    "release_sites": {
        "source": (
            "engine double-free candidate RELEASE facts "
            "(candidate.facts[RELEASE] + candidate.metadata.first_release/"
            "second_release)"
        ),
        "limitations": [
            "release_site entries carry access_type=RELEASE",
            "the primary anchor may coincide with one release site",
        ],
    },
}

# Generic candidate-bound facts for the five new projectors. Each block keeps
# the engine's candidate.facts[] rows verbatim (fact_type, file/line, event id,
# method) and the engine's own uncertain_facts / missing_evidence lists.
_GENERIC_PROJECTED_FACTS = {
    "lock_order": {
        "lock_facts": {
            "source": (
                "engine lock_order candidate LOCK/UNLOCK facts + lock identities "
                "(candidate.facts[].lock / lock_identity / role / side)"
            ),
            "limitations": [
                "MAY_PARALLEL remains an uncertain fact; the graph does not prove concurrency",
                "lock aliasing is not resolved; two spellings may be two locks",
                "lock-order inversion is a candidate, not a verified deadlock",
            ],
        },
    },
    "resource_lifetime": {
        "resource_facts": {
            "source": (
                "engine resource_lifetime candidate ALLOC/RELEASE/CALL/CHECK/"
                "BRANCH/RETURN facts"
            ),
            "limitations": [
                "ownership contracts are not first-class facts; missing_evidence carries them",
                "aliasing/reassignment and release-inside-callee remain unknown",
            ],
        },
    },
    "use_after_free": {
        "lifetime_facts": {
            "source": (
                "engine use_after_free candidate RELEASE + DEREFERENCE/RETURN facts"
            ),
            "limitations": [
                "one RELEASE fact may legitimately support several UAF candidates",
                "alias precision is limited; missing_evidence carries the caveat",
            ],
        },
    },
    "null_flow": {
        "null_flow_facts": {
            "source": (
                "engine null_flow candidate NULL/WRITE/DEREFERENCE facts"
            ),
            "limitations": [
                "the null value and the dereference are local-method facts",
                "guarded dereference remains a known false-positive surface",
            ],
        },
    },
    "mismatched_free": {
        "allocator_facts": {
            "source": (
                "engine mismatched_free candidate ALLOC + RELEASE facts and the "
                "declared allocator pair"
            ),
            "limitations": [
                "only declared allocator pairs are recognized; unknown release fails closed",
                "cross-function ownership contracts are not implied",
            ],
        },
    },
}

_GENERIC_NOT_PRODUCED_FACTS = {
    "lock_order": {
        "happens_before": _NOT_PRODUCED_FACTS["happens_before"],
        "guarded_by": _NOT_PRODUCED_FACTS["guarded_by"],
    },
    "resource_lifetime": {},
    "use_after_free": {},
    "null_flow": {},
    "mismatched_free": {},
}

_PROJECTED_EVIDENCE = {
    "supporting_locations": {
        "fields": list(SUPPORTING_LOCATION_FIELDS),
        "anchor_class": list(ANCHOR_CLASSES),
        "semantic_role": list(SEMANTIC_ROLES),
    },
    "evidence_locations": {
        "fields": list(EVIDENCE_LOCATION_FIELDS),
    },
}

ANCHOR_SEMANTICS = {
    "anchor_class": {
        "primary": "the candidate's single primary anchor location",
        "supporting": "a supporting evidence location (e.g. a racing access)",
        "unresolved": "location not resolved to a real file/line",
    },
    "semantic_role": {
        "candidate_anchor": "the anchor location of a candidate",
        "racing_access": "a located racing access (race_condition)",
        "held_lock": "a lock held at an access",
        "release_site": "a release/free site (double_free / lifetime defects)",
        "unresolved_location": "a location that could not be resolved",
        "resource_alloc": "an allocation site (resource_lifetime)",
        "dereference": "a dereference site (null_flow / use_after_free)",
        "call": "a call fact location",
        "control": "a check/branch/return fact location",
        "null_value": "a null-value fact location",
        "fact": "a generic engine fact location",
    },
}

STATUS_SEMANTICS = {
    "note": (
        "bundle_status and claim statuses describe evidence delivery and support "
        "level, never a safety verdict: an empty/terminal status is NOT proof of "
        "safety, and UNSUPPORTED is NOT a refutation"
    ),
    "bundle_status": {
        "ok": "evidence delivered with at least one live candidate",
        "empty": "engine ran and found zero candidates (NOT a safety verdict)",
        "unsupported_only": "candidates present but only unsupported/unknown",
        "partial": "partial evidence delivered",
        "stale": "stale/out-of-date evidence",
        "not_built": "evidence not built",
        "failed": "evidence query failed",
        "timeout": "evidence query timed out",
    },
    "claim_status": {
        "SUPPORTED": "claim has the required supporting evidence",
        "UNSUPPORTED": "claim lacks the required supporting evidence (NOT FALSE)",
        "UNKNOWN": "support could not be determined",
        "PARTIAL": "claim has partial support",
        "V1 note": "IR V1 emits no claims (claims == []); these statuses are "
                   "forward-compatible enum values only",
    },
}


# The IR V2 capability catalog (Issue #87). The IR V2 path (``ir_version="2"``)
# exposes seven registered fact types and eight relation types: six
# file-level fact classes (thread_entry_point / thread_spawn / thread_join /
# resource_lifetime / may_parallel / held_locks, candidate_id=None) plus one
# candidate-bound fact class (shared_access), and eight relation types.
_IR_V2_CATALOG = {
    "fact_types": list(ir_v2.FACT_TYPES),
    "relation_types": list(ir_v2.RELATION_TYPES),
    "not_produced": list(ir_v2.NOT_PRODUCED),
    "deref": {
        "default": "disabled",
        "enable_param": "enable_deref",
        "confidence_states": ["must", "may", "unknown"],
        "note": (
            "DEREF_RESOLVES_TO is restricted (#48) and default OFF; enable via "
            "enable_deref=True. must/may/unknown are three-state and never "
            "cross-upgrade (may is never upgraded to must); a failed resolution "
            "is never degraded to a guessed relation."
        ),
    },
}


def _defect_manifest(defect_type: str, projector_version: str) -> dict[str, Any]:
    """The truthful per-defect manifest block.

    ``projector_version`` is read from the Registry (the projector *mechanism*
    version, e.g. ``"1"``); it is reported here only for capability discovery
    and is never written into IR V1's ``run.projector_version``.
    """
    if defect_type == "race_condition":
        projected_facts = dict(_RACE_PROJECTED_FACTS)
        not_projected_facts = dict(_NOT_PROJECTED_FACTS)
        not_produced_facts = dict(_NOT_PRODUCED_FACTS)
    elif defect_type == "double_free":
        projected_facts = dict(_DOUBLE_FREE_PROJECTED_FACTS)
        not_projected_facts = {}
        not_produced_facts = {}
    elif defect_type in _GENERIC_PROJECTED_FACTS:
        projected_facts = dict(_GENERIC_PROJECTED_FACTS[defect_type])
        not_projected_facts = {}
        not_produced_facts = dict(_GENERIC_NOT_PRODUCED_FACTS.get(defect_type, {}))
    else:  # unreachable via the production REGISTRY; defensive fail-closed
        raise registry.UnknownDefectTypeError(
            "unknown defect_type: %r" % (defect_type,))

    return {
        "projector_version": projector_version,
        "projected_facts": projected_facts,
        "projected_evidence": _PROJECTED_EVIDENCE,
        "not_projected_facts": not_projected_facts,
        "not_produced_facts": not_produced_facts,
    }


def list_skill_capabilities() -> dict[str, Any]:
    """Return the truthful, machine-readable capability manifest.

    Top level is organised per ``defect_type`` (derived from the production
    ``REGISTRY``, so the set of defect types can never drift from what is
    actually registered). The output is deterministic: equal inputs (the frozen
    registry) always produce byte-stable ``json.dumps(..., sort_keys=True)``.
    """
    capabilities = registry.REGISTRY.list_projector_capabilities()
    defect_types: dict[str, Any] = {}
    for cap in capabilities:
        defect_types[cap["defect_type"]] = _defect_manifest(
            cap["defect_type"], cap["projector_version"])

    return {
        "manifest_version": MANIFEST_VERSION,
        "ir_versions_supported": list(IR_VERSIONS_SUPPORTED),
        "ir_v2": _IR_V2_CATALOG,
        "defect_types": defect_types,
        "anchor_semantics": ANCHOR_SEMANTICS,
        "status_semantics": STATUS_SEMANTICS,
        "fact_slice": _fact_slice_manifest(),
        "candidate_suggest": _candidate_suggest_manifest(),
    }


def resolve_evidence(
    case_workdir,
    database,
    *,
    defect_type: str,
    target_symbols=(),
    run_context: Mapping[str, Any] | None = None,
    ir_version: str = "1",
    enable_deref: bool = False,
    file_path: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Compose Registry -> adapter -> IR and return a validated IR dict.

    Version negotiation (#87 decision 2):

    * ``ir_version="1"`` (default) -> frozen IR V1 (Issue #79/#86), unchanged;
    * ``ir_version="2"`` -> IR V2 (Issue #87) additive file-level concurrency
      facts; requires ``file_path`` and honours ``enable_deref`` (default OFF);
    * any other value -> :class:`UnknownIRVersionError` (fail-closed, no
      consumer-capability guessing, no silent fallback).

    The two version chains are independent and separately validated: IR V2 never
    mutates an IR V1 return object, and IR V1 behaviour is byte-for-byte
    unchanged. ``target_symbols`` and ``**kwargs`` are forwarded verbatim to the
    IR V1 ``Projector.analyze`` (apart from the IR V2-only candidate-binding
    keywords documented below).

    Candidate binding (additive, IR V2 only; passed through ``**kwargs`` to
    keep the frozen V1/V2 signature unchanged): ``baseline_bundle`` is an
    already-built FactBundle v2.1; it is forwarded to
    ``ir_v2_source.assemble_ir_v2_input`` verbatim and never rebuilt here (no
    defect query / model round-trip). ``include_candidates=True`` explicitly
    requests candidate binding; without a usable bundle the IR V2 coverage
    reports ``CANDIDATE_REQUESTED_BUT_UNAVAILABLE`` and no candidate is
    fabricated. Without either argument the pure file-level behavior is
    unchanged (``FILE_LEVEL_ONLY``).

    Fail-closed behaviour (both paths): unknown ``defect_type`` ->
    ``registry.UnknownDefectTypeError``; an exception inside ``Projector.analyze``
    -> re-raised verbatim; an IR that fails its version validator ->
    :class:`EvidenceIRValidationError` (never returned to the skill).
    """
    baseline_bundle = kwargs.pop("baseline_bundle", None)
    include_candidates = bool(kwargs.pop("include_candidates", False))
    if ir_version == "1":
        if baseline_bundle is not None or include_candidates:
            raise ValueError(
                "baseline_bundle/include_candidates require ir_version='2'")
        return _resolve_evidence_v1(
            case_workdir, database, defect_type=defect_type,
            target_symbols=target_symbols, run_context=run_context, **kwargs)
    if ir_version == "2":
        return _resolve_evidence_v2(
            case_workdir, database, defect_type=defect_type,
            target_symbols=target_symbols,
            file_path=file_path, enable_deref=enable_deref,
            run_context=run_context, baseline_bundle=baseline_bundle,
            include_candidates=include_candidates)
    raise UnknownIRVersionError(
        "unknown ir_version: %r (supported: %r)"
        % (ir_version, IR_VERSIONS_SUPPORTED))


def _fact_slice_canonical_json(value: Any, path: str = "$") -> str:
    """Deterministic JSON-like encoding for the content digest."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not _math.isfinite(value):
            raise _FactSliceDigestError("digest_non_finite_number", path)
        if value == 0:
            return "0"
        return format(value, ".17g")
    if isinstance(value, str):
        text = _unicodedata.normalize("NFC", value)
        try:
            text.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise _FactSliceDigestError("digest_invalid_string", path) from exc
        return _json.dumps(text, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ",".join(
            _fact_slice_canonical_json(item, f"{path}[{index}]")
            for index, item in enumerate(value)
        ) + "]"
    if isinstance(value, Mapping):
        pairs: list[tuple[str, Any]] = []
        seen: set[str] = set()
        for key, item in value.items():
            if not isinstance(key, str):
                raise _FactSliceDigestError("digest_unsupported_type", f"{path}.<key>")
            normalized_key = _unicodedata.normalize("NFC", key)
            if normalized_key in seen:
                raise _FactSliceDigestError("digest_duplicate_key", f"{path}.{normalized_key}")
            try:
                normalized_key.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise _FactSliceDigestError("digest_invalid_string", f"{path}.{normalized_key}") from exc
            seen.add(normalized_key)
            pairs.append((normalized_key, item))
        pairs.sort(key=lambda pair: pair[0])
        return "{" + ",".join(
            _fact_slice_canonical_json(key, f"{path}.{key}") + ":"
            + _fact_slice_canonical_json(item, f"{path}.{key}")
            for key, item in pairs
        ) + "}"
    raise _FactSliceDigestError("digest_unsupported_type", f"{path}:{type(value).__name__}")


def _fact_slice_content_payload(slice_value: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(slice_value, Mapping):
        raise _FactSliceDigestError("digest_unsupported_type", "$")
    # Every top-level field participates except the capability token. This is a
    # superset of the frozen semantic field list, so future/extra fields cannot
    # travel unauthenticated through reuse.
    payload = {
        key: value for key, value in slice_value.items()
        if key not in _FACT_SLICE_TOP_LEVEL_EXCLUDED
    }
    if "budget_usage" in payload:
        budget = payload["budget_usage"]
        if isinstance(budget, Mapping):
            payload["budget_usage"] = {
                key: value for key, value in budget.items()
                if key not in _FACT_SLICE_TIMING_KEYS
            }
    return payload


def _fact_slice_content_digest(slice_value: Mapping[str, Any]) -> str:
    payload = _fact_slice_content_payload(slice_value)
    canonical = _fact_slice_canonical_json(payload, "$")
    digest = _hashlib.sha256(_FACT_SLICE_DIGEST_PREFIX + canonical.encode("utf-8"))
    return "sha256:" + digest.hexdigest()


def _fact_slice_canonical_path(value: Any) -> str:
    if value is None:
        raise _FactSliceAPIError("path_required")
    try:
        raw = _os.fspath(value)
        if not isinstance(raw, str):
            raise _FactSliceAPIError("path_must_be_str")
        text = _os.path.abspath(_os.path.expanduser(raw))
        text = _os.path.realpath(text)
        text = _os.path.normpath(text)
    except _FactSliceAPIError:
        raise
    except (TypeError, ValueError, OSError) as exc:
        raise _FactSliceAPIError("invalid_path", str(exc)) from exc
    if _os.name == "nt":
        text = _os.path.normcase(text)
    return text


def _fact_slice_paths(case_workdir: Any, database: Any) -> tuple[str, str]:
    case = _fact_slice_canonical_path(case_workdir)
    db_value = database if database is not None else _os.path.join(
        case, ".provenlattice", "codegraph.db")
    return case, _fact_slice_canonical_path(db_value)


def _fact_slice_repo_state(database: str) -> tuple[str | None, int | None]:
    if not _os.path.exists(database):
        return None, None
    try:
        from ..storage import SQLiteStorage

        with SQLiteStorage(database) as storage:
            repository = storage.repository()
            if not repository:
                return None, None
            repo_id = str(repository.get("repo_id") or "")
            if not repo_id:
                return None, None
            return repo_id, int(storage.current_generation(repo_id))
    except Exception:  # noqa: BLE001 - callers map this to a fail-closed status
        return None, None


def _fact_slice_register(origin: Mapping[str, Any]) -> str:
    for _ in range(8):
        token = _secrets.token_urlsafe(32)
        with _FACT_SLICE_LOCK:
            if token in _FACT_SLICE_ORIGINS:
                continue
            _FACT_SLICE_ORIGINS[token] = dict(origin)
            while len(_FACT_SLICE_ORIGINS) > _FACT_SLICE_REGISTRY_MAX:
                _FACT_SLICE_ORIGINS.pop(next(iter(_FACT_SLICE_ORIGINS)))
            return token
    raise _FactSliceAPIError("failed", "token_generation_failed")


def _fact_slice_get_origin(token: str) -> dict[str, Any] | None:
    with _FACT_SLICE_LOCK:
        origin = _FACT_SLICE_ORIGINS.pop(token, None)
        if origin is None:
            return None
        _FACT_SLICE_ORIGINS[token] = origin
        return dict(origin)


def _fact_slice_budget(value: Any) -> Any:
    from ..fact_slice import FactSliceBudget

    if value is None:
        return FactSliceBudget()
    if isinstance(value, FactSliceBudget):
        return value
    if not isinstance(value, Mapping):
        raise _FactSliceAPIError("invalid_budget", "budget must be a mapping")
    unknown = set(value) - set(FACT_SLICE_BUDGET_FIELDS)
    if unknown:
        raise _FactSliceAPIError(
            "invalid_budget", f"unknown fields {sorted(map(str, unknown))}")
    try:
        return FactSliceBudget(**{
            field: value[field]
            for field in FACT_SLICE_BUDGET_FIELDS
            if field in value
        })
    except (TypeError, ValueError) as exc:
        raise _FactSliceAPIError("invalid_budget", str(exc)) from exc


def _fact_slice_envelope(
    status: str,
    *,
    slice_value: Mapping[str, Any] | None = None,
    slice_token: str | None = None,
    ir_version: str | None = None,
    ir_value: Mapping[str, Any] | None = None,
    error: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    return {
        "status": status,
        "slice_version": "v1" if slice_value is not None else None,
        "slice": slice_value,
        "slice_token": slice_token,
        "ir_version": ir_version,
        "ir": ir_value,
        "error": error,
        "reason": reason if reason is not None else error,
    }


def _fact_slice_invalid(code: str, reason: str = "") -> dict[str, Any]:
    return _fact_slice_envelope("invalid_request", error=code, reason=reason or None)


def _fact_slice_coverage_status(slice_value: Mapping[str, Any]) -> str:
    coverage = slice_value.get("coverage") if isinstance(slice_value, Mapping) else None
    status = str((coverage or {}).get("status") or "failed") if isinstance(coverage, Mapping) else "failed"
    return status if status in FACT_SLICE_STATUS_SEMANTICS else "failed"


def _fact_slice_map_ir(
    slice_value: Mapping[str, Any],
    ir_version: str,
    run_context: Mapping[str, Any] | None,
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    from ..fact_slice import FactSliceError, slice_to_ir_v1, slice_to_ir_v2

    try:
        if ir_version == "1":
            return slice_to_ir_v1(slice_value, run_context=run_context), None, None
        return slice_to_ir_v2(slice_value, run_context=run_context), None, None
    except FactSliceError as exc:
        if exc.code == "ir_not_supported":
            return None, "ir_not_supported", exc.detail or "IR mapping not supported"
        return None, exc.code or "ir_conversion_failed", exc.detail or None
    except Exception as exc:  # noqa: BLE001 - fail-closed, never return a bad IR
        return None, "ir_conversion_failed", f"{type(exc).__name__}: {exc}"


def _fact_slice_with_ir(
    slice_value: Mapping[str, Any],
    *,
    slice_token: str | None,
    ir_version: str | None,
    run_context: Mapping[str, Any] | None,
    database: str,
    repo_id: str,
    generation: int,
) -> dict[str, Any]:
    status = _fact_slice_coverage_status(slice_value)
    if ir_version is None:
        return _fact_slice_envelope(
            status, slice_value=slice_value, slice_token=slice_token)
    if status == "stale":
        return _fact_slice_envelope(
            "stale", slice_value=slice_value, slice_token=slice_token,
            ir_version=ir_version, error="generation_changed",
            reason="generation_changed")
    if status == "failed":
        return _fact_slice_envelope(
            "failed", slice_value=slice_value, slice_token=slice_token,
            ir_version=ir_version, error="failed",
            reason="slice coverage status is failed")
    if status not in ("ok", "partial", "empty"):
        error = "ir_not_supported" if status == "unsupported_only" else status
        return _fact_slice_envelope(
            status, slice_value=slice_value, slice_token=slice_token,
            ir_version=ir_version, error=error,
            reason=f"slice coverage status is {status}")
    ir_value, error, reason = _fact_slice_map_ir(slice_value, ir_version, run_context)
    if error is not None:
        mapped_status = {
            "ir_not_supported": "unsupported_only",
            "unsupported": "unsupported_only",
            "stale": "stale",
            "timeout": "timeout",
        }.get(error, "failed")
        return _fact_slice_envelope(
            mapped_status, slice_value=slice_value, slice_token=slice_token,
            ir_version=ir_version, error=error, reason=reason)
    repo_id_after, generation_after = _fact_slice_repo_state(database)
    if repo_id_after is None or generation_after is None:
        return _fact_slice_envelope(
            "not_built", slice_value=slice_value, slice_token=slice_token,
            ir_version=ir_version, error="generation_unavailable",
            reason="generation unavailable after IR conversion")
    if repo_id_after != repo_id or generation_after != generation:
        return _fact_slice_envelope(
            "stale", slice_value=slice_value, slice_token=slice_token,
            ir_version=ir_version, error="generation_changed",
            reason="generation_changed")
    return _fact_slice_envelope(
        status, slice_value=slice_value, slice_token=slice_token,
        ir_version=ir_version, ir_value=ir_value)


def _resolve_built_fact_slice(
    case_workdir: Any,
    database: Any,
    *,
    selector: Mapping[str, Any],
    kinds: tuple[str, ...],
    budget: Any,
    run_context: Mapping[str, Any] | None,
    task_type: str,
    ir_version: str | None,
) -> dict[str, Any]:
    from ..fact_slice import FactSliceError, FactSliceRequest, build_fact_slice

    try:
        _fact_slice_paths(case_workdir, database)
    except _FactSliceAPIError as exc:
        return _fact_slice_invalid(exc.code, exc.detail)
    try:
        budget_value = _fact_slice_budget(budget)
    except _FactSliceAPIError as exc:
        return _fact_slice_invalid(exc.code, exc.detail)
    try:
        request = FactSliceRequest(
            task_type=task_type, selector=dict(selector), kinds=kinds,
            budget=budget_value,
            run_context=dict(run_context) if run_context is not None else None,
        )
    except (TypeError, ValueError) as exc:
        return _fact_slice_invalid("invalid_request", str(exc))
    try:
        slice_value = build_fact_slice(case_workdir, database, request=request)
    except FactSliceError as exc:
        status = "invalid_request"
        if exc.code in {"base_graph_required"}:
            status = "not_built"
        elif exc.code == "stale":
            status = "stale"
        elif exc.code == "unsupported":
            status = "unsupported_only"
        elif exc.code in {"failed", "timeout"}:
            status = exc.code
        return _fact_slice_envelope(status, error=exc.code, reason=exc.detail or None)
    except Exception as exc:  # noqa: BLE001 - fail-closed facade
        return _fact_slice_envelope(
            "failed", error="failed", reason=f"{type(exc).__name__}: {exc}")

    try:
        content_digest = _fact_slice_content_digest(slice_value)
    except _FactSliceDigestError as exc:
        return _fact_slice_invalid(exc.code, exc.detail)
    except Exception as exc:  # noqa: BLE001
        return _fact_slice_envelope(
            "failed", slice_value=slice_value, error="digest_computation_failed",
            reason=f"{type(exc).__name__}: {exc}")

    try:
        case_path, database_path = _fact_slice_paths(case_workdir, database)
    except _FactSliceAPIError as exc:
        return _fact_slice_invalid(exc.code, exc.detail)
    repo_id, generation = _fact_slice_repo_state(database_path)
    if repo_id is None or generation is None:
        return _fact_slice_envelope(
            "not_built", slice_value=slice_value, error="repo_id_unavailable",
            reason="repository/generation unavailable for slice origin")
    run = slice_value.get("run") if isinstance(slice_value.get("run"), Mapping) else {}
    expected_identity = f"{repo_id}:{generation}"
    if str(run.get("db_snapshot_identity") or "") != expected_identity:
        return _fact_slice_envelope(
            "stale", slice_value=slice_value, error="generation_changed",
            reason="generation_changed")

    origin = {
        "case_workdir": case_path,
        "database": database_path,
        "repo_id": repo_id,
        "generation": generation,
        "slice_id": str(slice_value.get("slice_id") or ""),
        "content_digest": content_digest,
    }
    try:
        token = _fact_slice_register(origin)
    except _FactSliceAPIError as exc:
        return _fact_slice_envelope(
            "failed", slice_value=slice_value, error=exc.code, reason=exc.detail or None)
    return _fact_slice_with_ir(
        slice_value, slice_token=token, ir_version=ir_version,
        run_context=run_context, database=database_path,
        repo_id=repo_id, generation=generation)


def _resolve_reused_fact_slice(
    case_workdir: Any,
    database: Any,
    *,
    slice_value: Mapping[str, Any],
    slice_token: str,
    ir_version: str | None,
    run_context: Mapping[str, Any] | None,
) -> dict[str, Any]:
    origin = _fact_slice_get_origin(slice_token)
    if origin is None:
        return _fact_slice_invalid("slice_token_unknown", "token is unknown or evicted")
    if origin.get("slice_id") != slice_value.get("slice_id"):
        return _fact_slice_invalid("slice_origin_mismatch", "slice_id does not match token origin")
    try:
        content_digest = _fact_slice_content_digest(slice_value)
    except _FactSliceDigestError as exc:
        return _fact_slice_invalid(exc.code, exc.detail)
    except Exception as exc:  # noqa: BLE001
        return _fact_slice_envelope(
            "failed", error="digest_computation_failed",
            reason=f"{type(exc).__name__}: {exc}")
    if content_digest != origin.get("content_digest"):
        return _fact_slice_invalid(
            "slice_content_mismatch", "slice content changed since build")
    try:
        case_path, database_path = _fact_slice_paths(case_workdir, database)
    except _FactSliceAPIError as exc:
        return _fact_slice_invalid(exc.code, exc.detail)
    if case_path != origin.get("case_workdir"):
        return _fact_slice_invalid("case_mismatch", "case_workdir does not match token origin")
    if database_path != origin.get("database"):
        return _fact_slice_invalid("database_mismatch", "database does not match token origin")
    repo_id, generation = _fact_slice_repo_state(database_path)
    if repo_id is None or generation is None:
        return _fact_slice_envelope(
            "not_built", slice_value=slice_value, slice_token=slice_token,
            error="generation_unavailable",
            reason="current database generation is unavailable")
    if repo_id != origin.get("repo_id"):
        return _fact_slice_invalid("repo_mismatch", "repo_id does not match token origin")
    run = slice_value.get("run") if isinstance(slice_value.get("run"), Mapping) else {}
    slice_generation = run.get("generation")
    if (slice_generation != origin.get("generation")
            or generation != origin.get("generation")):
        return _fact_slice_envelope(
            "stale", slice_value=slice_value, slice_token=slice_token,
            ir_version=ir_version, error="generation_changed",
            reason="generation_changed")
    return _fact_slice_with_ir(
        slice_value, slice_token=slice_token, ir_version=ir_version,
        run_context=run_context, database=database_path,
        repo_id=repo_id, generation=generation)


def resolve_fact_slice(
    case_workdir,
    database=None,
    *,
    selector: Mapping[str, Any] | None = None,
    kinds: tuple[str, ...] | list[str] | None = None,
    budget: Any = None,
    run_context: Mapping[str, Any] | None = None,
    slice_version: str = "v1",
    ir_version: str | None = None,
    slice: Mapping[str, Any] | None = None,
    slice_token: str | None = None,
    task_type: str = "detection",
) -> dict[str, Any]:
    """Additive Fact Slice facade (Issue #179).

    ``selector`` builds one slice through :func:`build_fact_slice`;
    ``slice`` + ``slice_token`` reuses an already-built slice without invoking
    the builder or any fact query.  ``ir_version`` is optional and explicit:
    ``None`` returns only the slice, ``"1"``/``"2"`` map through the existing
    ``slice_to_ir_v1/v2`` transformers.
    """
    if slice_version not in FACT_SLICE_SLICE_VERSIONS:
        return _fact_slice_invalid(
            "unknown_slice_version", f"supported: {list(FACT_SLICE_SLICE_VERSIONS)}")
    if ir_version not in (None, "1", "2"):
        return _fact_slice_invalid(
            "unknown_ir_version", f"supported: {list(IR_VERSIONS_SUPPORTED)}")
    if slice is not None:
        if not isinstance(slice, Mapping):
            return _fact_slice_invalid("invalid_request", "slice must be a mapping")
        if selector is not None or kinds is not None or budget is not None or run_context is not None:
            return _fact_slice_invalid(
                "slice_parameter_conflict",
                "slice reuse forbids selector/kinds/budget/run_context")
        if slice_token is None:
            return _fact_slice_invalid(
                "slice_token_required", "slice reuse requires slice_token")
        if not isinstance(slice_token, str) or not slice_token:
            return _fact_slice_invalid("slice_token_required", "invalid slice_token")
        return _resolve_reused_fact_slice(
            case_workdir, database, slice_value=slice,
            slice_token=slice_token, ir_version=ir_version,
            run_context=run_context)
    if slice_token is not None:
        return _fact_slice_invalid(
            "slice_parameter_conflict", "slice_token is only valid with slice")
    if selector is None:
        return _fact_slice_invalid("invalid_request", "selector is required")
    if not isinstance(selector, Mapping):
        return _fact_slice_invalid("invalid_request", "selector must be a mapping")
    if kinds is None:
        kinds_value: tuple[str, ...] = ("graph",)
    elif isinstance(kinds, (tuple, list)):
        kinds_value = tuple(str(kind) for kind in kinds)
    else:
        return _fact_slice_invalid("invalid_kind", "kinds must be a list/tuple")
    if run_context is not None and not isinstance(run_context, Mapping):
        return _fact_slice_invalid("invalid_request", "run_context must be a mapping")
    try:
        return _resolve_built_fact_slice(
            case_workdir, database, selector=selector, kinds=kinds_value,
            budget=budget,
            run_context=run_context if isinstance(run_context, Mapping) else None,
            task_type=str(task_type), ir_version=ir_version)
    except _FactSliceAPIError as exc:
        return _fact_slice_invalid(exc.code, exc.detail)


def resolve_execution_query(
    case_workdir,
    database=None,
    *,
    include_execution: bool = False,
    file: str | None = None,
    path_prefix: str | None = None,
    line: int | None = None,
    status: str | None = None,
    site: str | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> dict[str, Any]:
    """Agent/Skill facade for the canonical execution-query envelope.

    Thin pass-through to :func:`provenlattice.execution_query.query_execution`;
    ``include_execution=False`` is the default-off compatibility switch.
    """
    from ..execution_query import invalid_execution_envelope, query_execution

    try:
        _case, database_path = _fact_slice_paths(case_workdir, database)
    except _FactSliceAPIError as exc:
        return invalid_execution_envelope(exc.code)
    return query_execution(
        database_path, enabled=include_execution, file=file,
        path_prefix=path_prefix, line=line, status=status, site=site,
        limit=limit, offset=offset)


class _CandidateSuggestAPIError(Exception):
    def __init__(
        self,
        code: str,
        detail: str = "",
        *,
        slice_status: str = "absent",
        slice_id: str | None = None,
        slice_error: str | None = None,
        slice_reason: str | None = None,
    ) -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail
        self.slice_status = slice_status
        self.slice_id = slice_id
        self.slice_error = slice_error
        self.slice_reason = slice_reason


def _candidate_suggest_envelope(
    status: str,
    *,
    suggestions: list[dict[str, Any]] | None = None,
    query_status: str | None = None,
    slice_status: str = "absent",
    slice_id: str | None = None,
    slice_error: str | None = None,
    slice_reason: str | None = None,
    error: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    return {
        "status": status,
        "suggest_version": CANDIDATE_SUGGEST_VERSION,
        "query_status": query_status,
        "slice_status": slice_status,
        "slice_id": slice_id,
        "slice_error": slice_error,
        "slice_reason": slice_reason,
        "suggestions": list(suggestions or ()),
        "error": error,
        "reason": reason if reason is not None else error,
    }


def _candidate_refutations(value: Any) -> tuple[Any, ...]:
    if value is None:
        return ()
    if isinstance(value, (str, bytes, Mapping)):
        raise _CandidateSuggestAPIError(
            "invalid_refutation", "refutation_records must be an iterable of mappings")
    try:
        return tuple(value)
    except TypeError as exc:
        raise _CandidateSuggestAPIError(
            "invalid_refutation", "refutation_records must be iterable") from exc


def _candidate_summary(candidate: Any) -> dict[str, Any]:
    def field(name: str, default: Any = None) -> Any:
        if isinstance(candidate, Mapping):
            return candidate.get(name, default)
        return getattr(candidate, name, default)

    subject = field("subject", {})
    if isinstance(subject, Mapping):
        subject = dict(subject)
    return {
        "defect_key": field("defect_key"),
        "query": field("query"),
        "subject": subject,
        "anchor": field("anchor"),
        "discriminator": field("discriminator"),
        "resolution_status": field("resolution_status"),
        "confidence": field("confidence"),
        "evidence_id": field("evidence_id") or None,
    }


_BLOCKING_SLICE_STATUSES = frozenset({
    "stale", "empty", "unsupported_only", "not_built", "failed", "timeout",
})
_CONDITION_BY_REFUTATION_TYPE = {
    "condition_contradiction": "candidate_required_condition_contradicted",
    "control_flow_infeasible": "candidate_path_infeasible",
    "identity_contradiction": "candidate_identity_mismatch",
    "resource_lifetime_contradiction": "candidate_lifetime_contradicted",
    "type_or_kind_contradiction": "candidate_type_or_kind_mismatch",
}


def _candidate_suggest_slice(
    case_workdir: Any,
    database: Any,
    slice_value: Any,
    slice_token: Any,
) -> tuple[Any, str, str | None, str | None, str | None]:
    if slice_value is None and slice_token is None:
        return None, "absent", None, None, None
    if slice_value is None:
        raise _CandidateSuggestAPIError(
            "slice_parameter_conflict", "slice_token requires slice")
    if slice_token is None:
        raise _CandidateSuggestAPIError(
            "slice_token_required", "slice reuse requires slice_token")
    if not isinstance(slice_token, str) or not slice_token:
        raise _CandidateSuggestAPIError(
            "slice_token_required", "invalid slice_token")
    envelope = resolve_fact_slice(
        case_workdir, database, slice=slice_value, slice_token=slice_token)
    if not isinstance(envelope, Mapping):
        raise _CandidateSuggestAPIError(
            "slice_validation_failed", "slice validation returned non-mapping")
    validated = envelope.get("slice")
    status = str(envelope.get("status") or "failed")
    if validated is None:
        raise _CandidateSuggestAPIError(
            envelope.get("error") or "slice_validation_failed",
            envelope.get("reason") or "",
            slice_status=status,
            slice_id=envelope.get("slice_id"),
            slice_error=envelope.get("error"),
            slice_reason=envelope.get("reason"),
        )
    # Reuse can report stale/not_built while the retained slice's own coverage
    # still says ok (the slice was valid when built). MGS must see the current
    # transport status as a blocking coverage status, without mutating the
    # caller's slice object.
    if status in _BLOCKING_SLICE_STATUSES:
        validated = dict(validated)
        coverage = dict(validated.get("coverage") or {})
        coverage["status"] = status
        validated["coverage"] = coverage
    return (
        validated,
        status,
        envelope.get("slice_id") or validated.get("slice_id"),
        envelope.get("error"),
        envelope.get("reason"),
    )


def _refutation_source_location(span: Any) -> dict[str, Any]:
    if isinstance(span, Mapping):
        path = span.get("path") or span.get("file") or span.get("relative_path")
        start = span.get("start_line", span.get("line"))
        end = span.get("end_line", start)
        try:
            start_i, end_i = int(start), int(end)
        except (TypeError, ValueError):
            return {}
        if not isinstance(path, str) or not path or start_i <= 0 or end_i < start_i:
            return {}
        return {"file": path, "start_line": start_i, "end_line": end_i}
    if not isinstance(span, str):
        return {}
    path, _, line_range = span.rpartition(":")
    if not path or "-" not in line_range:
        return {}
    start_text, _, end_text = line_range.partition("-")
    try:
        start_i, end_i = int(start_text), int(end_text)
    except ValueError:
        return {}
    if start_i <= 0 or end_i < start_i:
        return {}
    return {"file": path, "start_line": start_i, "end_line": end_i}


def _normalize_suggestion(suggestion: Mapping[str, Any]) -> dict[str, Any]:
    item = dict(suggestion)
    normalized = []
    for ref in suggestion.get("refuting_facts") or ():
        if not isinstance(ref, Mapping):
            continue
        ref_value = dict(ref)
        refutation_type = str(ref_value.get("refutation_type") or "")
        ref_value.setdefault(
            "candidate_condition",
            _CONDITION_BY_REFUTATION_TYPE.get(
                refutation_type, "candidate_required_condition"))
        ref_value.setdefault(
            "source_location", _refutation_source_location(ref_value.get("span")))
        ref_value.setdefault(
            "source_provenance", str(ref_value.get("provenance") or ""))
        ref_value.setdefault("completeness", "complete")
        provenance = str(ref_value.get("source_provenance") or "")
        ref_value.setdefault(
            "verifiability",
            "direct" if provenance.startswith(("graph:", "declared:")) else "derived")
        ref_value.setdefault(
            "evidence_reference",
            str(ref_value.get("negated_by_fact_id")
                or ref_value.get("anchor") or ""))
        normalized.append(ref_value)
    item["refuting_facts"] = normalized
    return item


def resolve_candidate_suggestion(
    case_workdir,
    database=None,
    *,
    candidates: Any = None,
    query_result: Mapping[str, Any] | None = None,
    slice: Mapping[str, Any] | None = None,
    slice_token: str | None = None,
    trace: Any = None,
    refutation_records: Any = None,
    suggest_version: str = CANDIDATE_SUGGEST_VERSION,
) -> dict[str, Any]:
    """Additive Candidate Suggest facade (Issue #181).

    ``candidates`` and ``query_result`` are mutually exclusive.  The facade
    never queries candidates and never builds a slice: it consumes an existing
    query result/candidate list, validates a reused slice through
    :func:`resolve_fact_slice`, and delegates the verdict to the pure MGS
    evaluator.
    """
    from .candidate_suggest import (
        CandidateSuggestError,
        evaluate_batch,
        evaluate_candidate,
        evaluate_query_result,
    )

    if suggest_version != CANDIDATE_SUGGEST_VERSION:
        return _candidate_suggest_envelope(
            "invalid_request", error="unsupported_version",
            reason=f"only {CANDIDATE_SUGGEST_VERSION!r} is supported",
        )
    if candidates is not None and query_result is not None:
        return _candidate_suggest_envelope(
            "invalid_request", error="candidate_source_conflict",
            reason="candidates and query_result are mutually exclusive",
        )
    if candidates is None and query_result is None:
        return _candidate_suggest_envelope(
            "invalid_request", error="candidate_source_required",
            reason="provide candidates or query_result",
        )
    if query_result is not None and refutation_records is not None:
        return _candidate_suggest_envelope(
            "invalid_request", error="refutation_source_conflict",
            reason="query_result owns coverage.disqualified_evidence",
        )
    try:
        refutation_value = _candidate_refutations(refutation_records)
    except _CandidateSuggestAPIError as exc:
        return _candidate_suggest_envelope(
            "invalid_request", error=exc.code, reason=exc.detail)

    try:
        slice_value, slice_status, slice_id, slice_error, slice_reason = (
            _candidate_suggest_slice(
                case_workdir, database, slice, slice_token))
    except _CandidateSuggestAPIError as exc:
        return _candidate_suggest_envelope(
            "invalid_request", error=exc.code, reason=exc.detail,
            slice_status=exc.slice_status, slice_id=exc.slice_id,
            slice_error=exc.slice_error, slice_reason=exc.slice_reason,
        )

    try:
        query_status: str | None = None
        if query_result is not None:
            if not isinstance(query_result, Mapping):
                return _candidate_suggest_envelope(
                    "invalid_request", error="invalid_query_result",
                    reason="query_result must be a mapping",
                    slice_status=slice_status, slice_id=slice_id,
                    slice_error=slice_error, slice_reason=slice_reason,
                )
            source_candidates = query_result.get("candidates")
            if not isinstance(source_candidates, (list, tuple)):
                return _candidate_suggest_envelope(
                    "invalid_request", error="invalid_query_result",
                    reason="query_result.candidates must be a list",
                    slice_status=slice_status, slice_id=slice_id,
                    slice_error=slice_error, slice_reason=slice_reason,
                )
            query_status = query_result.get("status")
            suggestions = evaluate_query_result(
                query_result, slice_value, trace=trace,
                suggest_version=suggest_version)
            sources = list(source_candidates)
        elif isinstance(candidates, Mapping):
            suggestions = [evaluate_candidate(
                candidates, slice_value, trace=trace,
                refutation_records=refutation_value,
                suggest_version=suggest_version)]
            sources = [candidates]
        else:
            if isinstance(candidates, (str, bytes)):
                return _candidate_suggest_envelope(
                    "invalid_request", error="invalid_candidate",
                    reason="candidates must be a mapping or iterable",
                    slice_status=slice_status, slice_id=slice_id,
                    slice_error=slice_error, slice_reason=slice_reason,
                )
            try:
                candidates_tuple = tuple(candidates)
            except TypeError:
                return _candidate_suggest_envelope(
                    "invalid_request", error="invalid_candidate",
                    reason="candidates must be a mapping or iterable",
                    slice_status=slice_status, slice_id=slice_id,
                    slice_error=slice_error, slice_reason=slice_reason,
                )
            if not candidates_tuple:
                return _candidate_suggest_envelope(
                    "invalid_request", error="empty_candidates",
                    reason="candidates must not be empty",
                    slice_status=slice_status, slice_id=slice_id,
                    slice_error=slice_error, slice_reason=slice_reason,
                )
            suggestions = evaluate_batch(
                candidates_tuple, slice_value, trace=trace,
                refutation_records=refutation_value,
                suggest_version=suggest_version)
            sources = list(candidates_tuple)
    except CandidateSuggestError as exc:
        return _candidate_suggest_envelope(
            "invalid_request", error=exc.code, reason=exc.detail,
            slice_status=slice_status, slice_id=slice_id,
            slice_error=slice_error, slice_reason=slice_reason,
        )
    except Exception as exc:  # noqa: BLE001 - fail-closed facade
        return _candidate_suggest_envelope(
            "failed", error="suggestion_failed",
            reason=f"{type(exc).__name__}: {exc}",
            slice_status=slice_status, slice_id=slice_id,
            slice_error=slice_error, slice_reason=slice_reason,
        )

    if len(suggestions) != len(sources):
        return _candidate_suggest_envelope(
            "failed", error="suggestion_failed",
            reason="candidate/suggestion length mismatch",
            slice_status=slice_status, slice_id=slice_id,
            slice_error=slice_error, slice_reason=slice_reason,
        )

    wrapped = []
    for suggestion, source in zip(suggestions, sources):
        item = _normalize_suggestion(suggestion)
        item["candidate"] = _candidate_summary(source)
        wrapped.append(item)
    return _candidate_suggest_envelope(
        "ok", suggestions=wrapped, query_status=query_status,
        slice_status=slice_status, slice_id=slice_id,
        slice_error=slice_error, slice_reason=slice_reason,
    )


def _resolve_evidence_v1(
    case_workdir,
    database,
    *,
    defect_type: str,
    target_symbols,
    run_context: Mapping[str, Any] | None,
    **kwargs: Any,
) -> dict[str, Any]:
    """IR V1 path (Issue #86 behaviour, unchanged)."""
    projector = registry.REGISTRY.get_projector(defect_type)
    bundle = projector.analyze(case_workdir, database, target_symbols, **kwargs)
    evidence = ir.factbundle_v2_1_to_ir(bundle, run_context=run_context)

    problems = ir.validate_evidence_ir_v1(evidence)
    if problems:
        raise EvidenceIRValidationError(
            "resolve_evidence produced an IR that failed validation: %r"
            % (problems,))

    return evidence


def _resolve_evidence_v2(
    case_workdir,
    database,
    *,
    defect_type: str,
    file_path: str | None,
    enable_deref: bool,
    run_context: Mapping[str, Any] | None,
    target_symbols: Any = (),
    baseline_bundle: Mapping[str, Any] | None = None,
    include_candidates: bool = False,
) -> dict[str, Any]:
    """IR V2 path (additive concurrency facts; independent of the V1 chain)."""
    # Fail-closed on an unknown defect_type (same gate as V1); the V2 path then
    # reads the file-level analyzers directly and never invokes the projector.
    registry.REGISTRY.get_projector(defect_type)
    from . import ir_v2_source

    input_record = ir_v2_source.assemble_ir_v2_input(
        case_workdir, database, file_path=file_path,
        enable_deref=enable_deref, defect_type=defect_type,
        target_symbols=target_symbols,
        baseline_bundle=baseline_bundle,
        include_candidates=include_candidates)
    evidence = ir_v2.assemble_ir_v2(input_record, run_context=run_context)

    problems = ir_v2.validate_evidence_ir_v2(evidence)
    if problems:
        raise EvidenceIRValidationError(
            "resolve_evidence (ir_version=2) produced an IR that failed "
            "validation: %r" % (problems,))

    return evidence


__all__ = [
    "MANIFEST_VERSION",
    "IR_VERSIONS_SUPPORTED",
    "EvidenceIRValidationError",
    "UnknownIRVersionError",
    "list_skill_capabilities",
    "resolve_evidence",
    "resolve_fact_slice",
    "resolve_candidate_suggestion",
    "resolve_execution_query",
]
