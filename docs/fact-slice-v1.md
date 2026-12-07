# Fact Slice V1

Fact Slice V1 is a read-only selection layer over the existing graph, analysis,
defect and evidence queries. It returns a bounded, deterministic set of facts
with provenance, coverage, limitations and per-candidate coverage. It does not
produce a verdict, create a fact store, or add another IR.

## PR-A scope

Implemented in `src/provenlattice/fact_slice.py`:

- request/selector/budget validation;
- graph facts from `GraphQuery` (symbol) and read-only storage batches
  (file/scope);
- analysis facts from `analysis_query` (per file/feature, existing state only);
- defect candidates from `query_defect_candidates` (one batch query);
- single-candidate evidence via the existing FactBundle v2.1 / IR V1 path;
- file-level concurrency evidence via the existing IR V2 input path;
- deterministic budget, truncation and per-candidate coverage;
- `slice_to_ir_v1` / `slice_to_ir_v2` reuse the existing IR transformers.

Not part of PR-A: Candidate Suggest, Skill API, FactBundle v2.2, TI-07/TI-10,
new tables, candidate DB or ledger.

## Input

```python
FactSliceRequest(
    task_type="detection",  # detection|codegen|explain|audit
    selector={"kind": "symbol", "symbol": "foo"},
    kinds=("graph",),       # graph|analysis|defect|evidence
    budget=None,
    run_context=None,
)
```

Selectors (exactly one):

- `{"kind": "symbol", "symbol": "foo", "max_hops": 1}`
- `{"kind": "file", "path": "src/a.c"}`
- `{"kind": "defect_candidate", "candidate_ids": ["C1", "C2"], "defect_type": "race_condition"}`
- `{"kind": "scope", "path": "src", "max_files": 20}`

Rules:

- `defect` and `evidence` kinds are mutually exclusive.
- `evidence` is single-candidate only and requires `defect_type`.
- `candidate_ids` are 1..`max_candidates`, unique and order-preserving.
- Paths are repo-relative; absolute paths and `..` are rejected.
- Invalid input fails closed with a `FactSliceError` code.

## Budget

`FactSliceBudget` defaults are **design references, not frozen product
defaults**:

```text
max_facts=20, max_relations=12, max_locations=20,
max_payload_bytes=16384, max_candidates=50, max_files=20
```

Truncation is deterministic: candidate anchors and critical-path facts first,
then confidence/resolution/type/id. A truncated critical path sets
`truncation.critical_path_truncated` and the slice cannot be treated as complete
evidence. The consumer must DEFER.

## Output

```text
slice_id, run, selector,
facts[], relations[], locations[], provenance[],
coverage, limitations, truncation, budget_usage,
candidate_coverage
```

`_internal` is a private implementation channel for the existing IR
transformers; it is not part of the consumer contract.

`budget_usage` reports code-determined counts and runtime timings. It does not
contain an estimated token count.

## Usage

```python
from provenlattice.fact_slice import FactSliceRequest, build_fact_slice

value = build_fact_slice(
    "/repo", "/repo/.provenlattice/codegraph.db",
    request=FactSliceRequest(
        task_type="detection",
        selector={"kind": "defect_candidate",
                  "candidate_ids": ["E-DEFECT-..."],
                  "defect_type": "race_condition"},
        kinds=("defect",),
    ),
)
```

## Errors

Stable codes include: `invalid_selector`, `invalid_kind`,
`invalid_kind_combination`, `evidence_requires_single_candidate`,
`invalid_budget`, `too_many_candidates`, `not_found`, `base_graph_required`,
`stale`, `unsupported`, `failed`, `timeout`, `ir_not_supported`,
`ir_validation_failed`.

`empty` is not safety; `UNSUPPORTED` is not false; `INEXACT`/`UNRESOLVED` is
not an absent fact.

## IR mapping

- Single-candidate evidence with a FactBundle v2.1: `slice_to_ir_v1()` →
  `ir.factbundle_v2_1_to_ir()` → frozen Evidence IR V1.
- File-level concurrency: `slice_to_ir_v2()` →
  `ir_v2.assemble_ir_v2()` → existing IR V2.
- Batch candidates: no IR V1 mapping in PR-A.
- General graph facts: not opened by default; requires an Owner-approved
  additive IR V2 profile. No third IR is created.
