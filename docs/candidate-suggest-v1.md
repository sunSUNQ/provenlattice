# Minimal Graph Suggest V1 — Candidate-level CONFIRM / REFUTE / DEFER

> Issue: `sunSUNQ/issue-pilot#180` · Type: feature · Status: V1 additive
>
> This document describes the pure evaluator in
> `src/provenlattice/evidence_projection/candidate_suggest.py`. It is the
> input/output contract, not a claim that any particular bug exists.

## 1. Purpose

Minimal Graph Suggest answers a bounded, auditable question:

> Given the facts already attached to a candidate, plus the slice/trace context
> and the explicit elimination records supplied by the caller, how far does the
> available evidence support a suggestion?

It does **not** decide whether a defect exists in the real world. It produces
one of three verdicts:

| Verdict | Meaning |
|---|---|
| `CONFIRM` | The candidate's own resolved facts support it, and nothing complete contradicts it. |
| `REFUTE` | One or more **explicit, complete, trusted, identity-matched** elimination records contradict it. |
| `DEFER` | Everything else. `DEFER` is a normal and safe result, not an error. |

The evaluator is pure: no storage, no query, no analysis, no model call, no
network, no file writes, and no mutation of its inputs.

## 2. Public API

```python
from provenlattice.evidence_projection.candidate_suggest import (
    evaluate_candidate,
    evaluate_batch,
    evaluate_query_result,
    extract_refutations,
    _scan_refutations,
)

evaluate_candidate(candidate, slice_value=None, *, trace=None,
                   refutation_records=(), suggest_version="v1") -> dict
evaluate_batch(candidates, slice_value=None, *, trace=None,
               refutation_records=(), suggest_version="v1") -> list[dict]
evaluate_query_result(query_result, slice_value=None, *, trace=None,
                      refutation_records=None, suggest_version="v1") -> list[dict]
extract_refutations(candidate, records) -> list[dict]
_scan_refutations(candidate, records) -> (refutations, rejected_matches)
```

- `evaluate_query_result` reads elimination records from
  `query_result["coverage"]["disqualified_evidence"]` when
  `refutation_records` is not supplied. This is the only refutation source V1
  is allowed to consume; it never runs a query.
- `_scan_refutations` is exposed for the acceptance tests. It returns complete
  refutations plus identity-matched records that were rejected as
  `partial_refutation` or `untrusted_source`; those rejected matches force
  `DEFER`.
- Every input error raises `CandidateSuggestError` with a stable `code`
  instead of returning a partially-filled suggestion.

## 3. Candidate input

Required fields (missing/empty/invalid → `invalid_candidate`):

| Field | Type | Notes |
|---|---|---|
| `defect_key` | non-empty str | Matrix key, e.g. `4.2`. |
| `anchor` | non-empty str | Candidate anchor id. |
| `discriminator` | non-empty str | Reformat-stable identity. |
| `resolution_status` | `resolved` / `ambiguous` / `unresolved` | CONFIRM requires `resolved`; REFUTE rejects `unresolved` but may use `ambiguous` with a complete refutation. |
| `facts` | list/tuple of mappings | The **authoritative** positive facts; never recomputed from the slice. |

Optional fields with safe defaults: `evidence_id`, `uncertain_facts`,
`source_evidence`, `missing_evidence`, `subject`, `metadata`, `paths`.

`candidate_id` is `evidence_id` when present and non-empty; otherwise a
deterministic synthetic id `cs:<sha256(defect_key, anchor, discriminator)[:24]>`
is generated and `candidate_id_synthetic` is `true`.

## 4. Slice input

`slice_value` is a Fact Slice V1 dict (issue #178) or `None`. V1 reads only
the context keys below; it does not read slice facts for support:

| Key | Use |
|---|---|
| `slice_id` | Echoed to the output. |
| `coverage.status` | `ok` / `partial` / `absent` continue; `empty` → `defer_empty`; `unsupported_only` → `defer_unsupported`; `stale` / `failed` / `not_built` / `timeout` → `defer_stale`. |
| `truncation.critical_path_truncated` | `true` → `defer_critical_path_truncated`. Non-critical truncation is allowed. |
| `candidate_coverage` | For CONFIRM only: if non-empty, the candidate must be present with `status == "ok"`. Missing/omitted → `defer_candidate_not_in_slice`; truncated → `defer_critical_path_truncated`. |
| `limitations` | Merged into the output. |

A slice with `coverage.status == "absent"` behaves like `None`: CONFIRM is
allowed and the output carries the `slice_absent` limitation.

**Defect selector limitation:** the Fact Slice defect selector currently fails
on real candidate facts (`unhashable list`), so V1 does not use defect slices.
Pass `slice_value=None` or a graph/file slice; V1 never tries to repair or
bypass that bug.

## 5. Refutation input and whitelist

`refutation_records` are existing elimination records (today:
`coverage.disqualified_evidence`). V1 does **not** implement a refutation
producer, a new query, or an exposure interface.

A record is a **complete refutation** only when all of the following hold:

1. `reason` is on the V1 whitelist (table below);
2. `provenance` starts with `graph:` or `declared:` (direct/trusted);
3. identity matches exactly: `defect_key` equal **and** (`anchor` equal or
   `discriminator` equal);
4. a real negation id is available: `negated_by_fact_id` when absent/None
   falls back to the record's `anchor` (the existing elimination-record shape);
   explicit empty/non-string values are invalid and make the record partial;
5. `anchor` is a non-empty string and `span` parses as
   `path:start_line-end_line` (or a mapping with the same fields).

| Reason | `refutation_type` |
|---|---|
| `GUARDED`, `INTERVENING_DEF`, `CALL_INTERVENING_DEF`, `USE_IS_RELEASE`, `USE_READS_POINTER_VALUE` | `condition_contradiction` |
| `PATH_DISJOINT`, `CALL_PATH_DISJOINT`, `BRANCHED_BEFORE_USE` | `control_flow_infeasible` |
| `MEMBER_MISMATCH`, `CALL_MEMBER_MISMATCH` | `identity_contradiction` |
| `STORAGE_OWNER`, `STORAGE_OWNER_FUNCTION_STATIC`, `PAIR_CALLER_OWNS`, `DECLARED_CONSUMES`, `INFERRED_CONSUMES`, `RAII_WRAPPER_TYPE`, `RETURN_TRANSFER`, `ESCAPE_RETURN`, `ESCAPE_TO_SHARED` | `resource_lifetime_contradiction` |

Everything else is ignored as a refutation, including `ARGUMENT_POSITION_UNVERIFIABLE`,
`ORDINAL_NOT_DECLARED`, `SOURCE_AMBIGUOUS_LINE`, `SINK_AMBIGUOUS_LINE`,
`ARG_ROOT_NOT_LISTED`, `missing_evidence`, `empty`, `unsupported`, `INEXACT`
and unknown reasons.

Classification of identity-matched records:

- whitelist + trusted + complete → **complete refutation**;
- `provenance` starts with `inferred:` or a required field is missing →
  **partial** (`defer_partial_refutation`);
- other/absent provenance → **untrusted** (`defer_untrusted_source`).

## 6. Decision contract

### CONFIRM

All must hold:

1. slice is absent, or `coverage.status` is `ok`/`partial` and
   `critical_path_truncated` is false;
2. if the slice has a non-empty `candidate_coverage`, the candidate is present
   with `status == "ok"`;
3. `resolution_status == "resolved"`;
4. at least one citable positive fact exists, and the candidate has a
   non-empty `source_evidence` or a real (non-synthetic) `evidence_id`;
5. no `decisive=true` uncertain fact;
6. no complete refutation, and no partial/untrusted matched refutation.

### REFUTE

All must hold:

1. at least one complete refutation (see §5);
2. no supporting facts;
3. identity is not `unresolved`; `ambiguous` is allowed only with a complete, exactly matched refutation and no support;
4. slice is not `empty` / `unsupported_only` / `stale` / `failed` /
   `not_built` / `timeout` and is not critically truncated;
5. no partial or untrusted matched refutation;
6. no `decisive=true` uncertain fact (a decisive unknown forces DEFER);
7. refutations come only from explicit elimination records. `missing_evidence`,
   `empty`, `unsupported`, `INEXACT` and unknown reasons never construct a
   refutation.

The `candidate_coverage` membership rule is CONFIRM-only: an eliminated
candidate is expected to be absent from the published slice's
`candidate_coverage`, so requiring membership would make REFUTE unreachable.

### DEFER

Every other case. Reason tokens (stable constants):

```text
defer_missing_evidence        defer_empty
defer_unsupported             defer_inexact_identity
defer_unresolved_identity     defer_conflicting_evidence
defer_partial_refutation      defer_stale
defer_untrusted_source        defer_critical_path_truncated
defer_no_positive_support     defer_candidate_not_in_slice
```

Decision reasons for the two positive verdicts are
`confirmed_by_supporting_facts` and `refuted_by_positive_counter_evidence`.

## 7. Output schema (stable)

```text
candidate_id              str
candidate_id_synthetic    bool
verdict                   "CONFIRM" | "REFUTE" | "DEFER"
supporting_facts          list[dict]   # citable candidate facts, verbatim copies
refuting_facts            list[dict]   # complete refutations only
evidence_references       list[str]    # source_evidence, evidence_id, fact refs, negated fact ids, trace refs
coverage_status           "absent" | slice coverage status
limitations               list[str]    # slice + candidate + trace + verdict notes
decision_reason           str
slice_id                  str | None
```

Each `refuting_facts` entry:

```text
reason, refutation_type, provenance, negated_by_fact_id,
defect_key, anchor, discriminator, subject, subject_identity,
method, detail, span {path, start_line, end_line}
```

`partial` / `untrusted` records are never emitted as `refuting_facts`, but they
appear in `limitations` (`partial_refutation_ignored`,
`untrusted_refutation_ignored`) and force `DEFER`.

## 8. Error codes (fail-closed)

| Code | When |
|---|---|
| `invalid_candidate` | Missing/empty required field; unknown `resolution_status`; malformed fact lists; non-iterable batch. |
| `invalid_slice` | Slice is not a mapping; missing/malformed coverage; unknown coverage/candidate-coverage status; malformed limitations. |
| `invalid_refutation` | `refutation_records` is not iterable or contains a non-mapping. |
| `invalid_query_result` | Query result is not a mapping; malformed candidates/coverage. |
| `invalid_trace` | Trace is not a mapping/list, an entry is not mapping/string, or refs/limitations have the wrong type. |
| `unsupported_version` | `suggest_version` is not `"v1"`. |

## 9. Trace

`trace` is optional context. V1 reads trace-chain steps (`refs`, `label`,
`ground`, `step_type`) as well as `evidence_references` (list),
`event_id` / `point` / `fact_id` / `access_id` and `limitations` from a trace
mapping or a list of mappings/strings. `ground="fact"` refs become evidence
references; `ground="limitation"` (or `step_type="limitation"`) labels become
limitations. Trace only adds references and limitations; it never changes the
verdict.

## 10. Limitations

- No Refutation Producer/Exposure, no new query, no candidate DB, no ledger,
  no third IR.
- No generic refutation inference: a missing elimination record is not
  evidence of anything.
- V1 consumes currently available elimination records via the record's
  `anchor` (falling back from an optional `negated_by_fact_id`). It does not
  guarantee end-to-end REFUTE for published candidates: those candidates are
  the ones the query did not eliminate, so a matching explicit record is
  normally absent. REFUTE is reachable when the caller supplies a matching
  elimination record (for example, a hypothesis evaluated against a query
  result's `coverage.disqualified_evidence`).
- The Fact Slice defect selector bug is out of scope; use a graph/file slice
  or `slice_value=None`.
- `Skill API resolve_candidate_suggestion` is deliberately not part of V1.
- Verdicts are evidence-resolution statements, not calibrated probabilities.

## 11. Rollback

The change is additive: three new files only.

- `src/provenlattice/evidence_projection/candidate_suggest.py`
- `tests/test_candidate_suggest.py`
- `docs/candidate-suggest-v1.md`

Deleting these three files restores the baseline. There is no API, schema, DB,
IR, storage or consumer migration; no existing module imports this one.
