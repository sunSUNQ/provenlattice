# Candidate Suggest Skill API

> Additive Skill API facade over Minimal Graph Suggest V1 (Issue #181).
> Baseline: ProvenLattice main `56c9858`; MGS V1 / Fact Slice V1 / Skill API V1
> are already merged.

## 1. Purpose

`resolve_candidate_suggestion()` gives an Agent one call for:

- Candidate summary
- `CONFIRM` / `REFUTE` / `DEFER`
- supporting facts / refuting facts
- evidence references
- coverage / limitations
- decision reason
- slice/query state

It never queries candidates and never builds a Fact Slice. It consumes an
existing `query_result` or candidate list, optionally validates a reused
`slice + slice_token`, and delegates the verdict to the pure MGS evaluator.

## 2. API

```python
from provenlattice.evidence_projection.skill_api import (
    resolve_candidate_suggestion,
)

result = resolve_candidate_suggestion(
    case_workdir,
    database=None,
    *,
    candidates=None,          # Mapping -> single; non-Mapping iterable -> batch
    query_result=None,        # existing query_defect_candidates() output
    slice=None,               # raw Fact Slice dict (envelope["slice"])
    slice_token=None,         # required with slice; reuse validation
    trace=None,               # shared optional
    refutation_records=None,  # candidates mode only
    suggest_version="v1",
)
```

### Candidate source

`candidates` and `query_result` are mutually exclusive.

- A `candidates` Mapping is one candidate.
- A non-Mapping iterable is a batch, evaluated in input order.
- `query_result` uses its `candidates` and `coverage.disqualified_evidence`.
- Explicit `refutation_records` are only accepted with `candidates`; combining
  them with `query_result` is `invalid_request / refutation_source_conflict`.

The API does not call `query_defect_candidates`; it cannot fetch candidates by
id. The caller must pass the result of one existing query.

### Slice

- `slice=None` + no token: no slice, `slice_status="absent"`, `slice_absent`
  limitation.
- `slice + slice_token`: calls the existing `resolve_fact_slice` reuse path.
  It does not call the builder or any fact query.
- An invalid token or missing pairing is `invalid_request`.
- A retained slice whose reuse status is `stale`, `empty`, `unsupported_only`,
  `not_built`, `failed` or `timeout` is passed to MGS with that status as a
  blocking coverage state; suggestions are `DEFER`, and `slice_status` is
  explicit. The caller's slice object is not mutated.
- Do not use Fact Slice `defect_candidate` selectors; the current defect
  selector is lossy and can raise `unhashable list`. Use graph/file slices or
  `slice=None`.

### Trace

`trace` is one optional shared trace (step list/mapping). It contributes only
evidence references and limitation labels; it never changes the verdict.
Per-candidate batch traces are not part of V1; call the single-candidate mode
for that.

### Refutations

`query_result` mode derives refutations from
`coverage.disqualified_evidence`. Candidate mode accepts the same records via
`refutation_records`.

MGS V1 emits complete refutations only. Its current `refuting_facts` entries
carry `reason/refutation_type/provenance/negated_by_fact_id/anchor/.../span`;
the Skill API normalizes them additively with:

- `candidate_condition`
- `source_location` (`file/start_line/end_line`, parsed from `span`)
- `source_provenance`
- `completeness="complete"`
- `verifiability`
- `evidence_reference`

The underlying complete-only decision is unchanged; partial/untrusted/
conflicting evidence remains `DEFER`.

## 3. Envelope

```python
{
    "status": "ok" | "invalid_request" | "failed",
    "suggest_version": "v1",
    "query_status": str | None,
    "slice_status": str,       # "absent" or resolve_fact_slice status
    "slice_id": str | None,
    "slice_error": str | None,
    "slice_reason": str | None,
    "suggestions": [Suggestion, ...],
    "error": str | None,
    "reason": str | None,
}
```

`status="ok"` only means the API evaluated successfully. It does not mean
`CONFIRM`; `suggestions=[]` does not mean safe. Check `query_status`,
`slice_status` and each suggestion.

### Suggestion

```python
{
    "candidate": {
        "defect_key", "query", "subject", "anchor", "discriminator",
        "resolution_status", "confidence", "evidence_id",
    },
    "candidate_id", "candidate_id_synthetic",
    "verdict": "CONFIRM" | "REFUTE" | "DEFER",
    "supporting_facts", "refuting_facts",
    "evidence_references",
    "coverage_status", "limitations", "decision_reason", "slice_id",
}
```

The candidate summary deliberately omits `facts`/`uncertain_facts`/`paths`/
`metadata`; candidate facts are already in `supporting_facts`.

## 4. Agent consumption

- `CONFIRM`: use `supporting_facts` and `evidence_references`; keep
  `limitations`.
- `REFUTE`: only with complete `refuting_facts`; keep the full refutation
  identity, source location and provenance. Never reduce it to a label.
- `DEFER`: not FALSE and not safe. Keep the decision reason, coverage,
  limitations, query status and slice status; send to verification/human
  review.
- Never derive `REFUTE` from `missing_evidence`, `empty`, `unsupported_only`,
  `INEXACT`, `UNRESOLVED`, partial refutations or untrusted provenance.
- Never treat an empty suggestions list or `status="ok"` as “no vulnerability”.

## 5. Manifest

`list_skill_capabilities()` keeps `manifest_version="1"` and all existing keys;
it adds one top-level segment:

```python
"candidate_suggest": {
    "manifest_version": "1",
    "suggest_versions_supported": ["v1"],
    "verdicts": ["CONFIRM", "REFUTE", "DEFER"],
    "decision_reasons": [...14 stable reasons...],
    "candidate_sources": ["query_result", "candidates"],
    "refutation_source": "coverage.disqualified_evidence",
    "slice_reuse": {"requires_slice_token": True, "validates": [...]},
    "trace": {"mode": "shared_optional"},
    "status_semantics": {...},
}
```

The existing F24/F26 manifest key-set tests are narrowly updated to add
`candidate_suggest` to the top-level key set; all old key/value assertions
remain. F26 is the same additive-manifest sync, required because any new
top-level key otherwise violates its exact old-key subtraction.

## 6. Compatibility and rollback

- `resolve_evidence()` signature/default/exceptions/returns unchanged.
- `resolve_fact_slice()` unchanged; the new API only calls its reuse path.
- MGS evaluator, Fact Slice, IR V1/V2, Engine/Candidate/Storage unchanged.
- Rollback: remove `resolve_candidate_suggestion` and helpers, remove the
  `candidate_suggest` manifest key and `__all__` entry, delete this doc and the
  new test, restore the F24 key set. No DB/schema/IR migration.

## 7. Boundaries

- No Candidate query, Slice builder, model call, Candidate DB, Ledger or third
  IR in the API.
- No Refutation Producer/Exposure.
- No Prompt/Skill change.
- Old evidence path and IR consumers are unaffected.
