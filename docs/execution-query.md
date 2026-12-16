# Reading execution relations (Issue #199 / B4)

Build the isolated execution extension with `--build-execution` as described
in `docs/execution-asset-contract-v1.md`, `docs/execution-arguments.md` and
`docs/execution-targets.md`.  Reading it is a separate, explicit switch that
defaults to **off** at every entry point.

## 1. Switch and default compatibility

| Surface | Explicit opt-in | Default behavior |
|---|---|---|
| CLI | `provenlattice execution <repo> --include-execution [filters]` or any read command with `--include-execution` | `execution` returns `status=disabled`; existing commands keep their A3 response unchanged and never read extension assets |
| Query | `GraphQuery.get_execution(include_execution=True, ...)` | `include_execution=False` returns `disabled` without opening extension assets |
| Fact Slice | `FactSliceRequest(..., include_execution=True)` / `build_fact_slice` | no `execution` key and no execution facts |
| Evidence IR | `slice_to_ir_v1` / `slice_to_ir_v2` on a slice with `execution` | existing IR blocks unchanged; no `execution` key |
| Agent / Skill API | `resolve_execution_query(..., include_execution=True)` / `resolve_fact_slice(..., selector={..., "include_execution": true})` | disabled; `list_skill_capabilities()["fact_slice"]["execution_query"]` declares the surface |

The switch never builds assets, never opens SQLite when disabled and never
writes base nodes/edges/relations.  In the frozen `resolve_fact_slice`
signature the opt-in is carried by the selector key `include_execution: true`
(the new `resolve_execution_query` facade exposes it as a keyword).  An enabled read only accepts a manifest
whose `base_generation` equals the current base generation and whose
`input_version` equals `EXECUTION_INPUT_VERSION` (currently `3`).

## 2. Query status contract

`query_execution(database, enabled=True, ...)` returns the same canonical
`execution-query-v1` envelope used by all five surfaces:

| status | meaning | entries |
|---|---|---|
| `disabled` | switch off; no asset read | `[]` |
| `not_built` | no manifest/repository/database | `[]` |
| `stale` | input version or base generation mismatch | `[]` |
| `unavailable` | other-repo manifest, incompatible/invalid manifest, missing tables, corrupt/tampered payload | `[]` |
| `built_empty` | built successfully with zero execution facts | `[]` |
| `ready` | built, same-generation assets read; `counts.matched` may be `0` when a filter selects no site | filtered entries |
| `failed` | invalid filter or unexpected query failure; fail-closed | `[]` |

Zero matches never mask an unbuilt, stale or unavailable asset set:
`ready` with `counts.matched == 0` and `counts.total > 0` is distinct from
`built_empty` (`total == 0`) and from `not_built` / `stale` / `unavailable`.

Target three-state values inside an entry are `resolved`, `candidate` and
`unresolved`, with the controlled reasons documented in
`docs/execution-targets.md`.  A `candidate` stays a candidate in every
projection: it never becomes a resolved target, a fact relation or a `CALLS`
edge.

## 3. Envelope and entry shape

```python
from provenlattice.execution_query import query_execution

result = query_execution(
    database, enabled=True, file="src/exec_cases.c", status=None,
    line=None, site=None, limit=None, offset=0)
```

```json
{
  "version": "execution-query-v1",
  "enabled": true,
  "status": "ready",
  "reason": null,
  "selector": {"file": "src/exec_cases.c", "path_prefix": null,
               "line": null, "status": null, "site": null},
  "counts": {"total": 10, "matched": 6, "returned": 6,
             "resolved": 2, "candidate": 2, "unresolved": 2},
  "entries": [
    {
      "fact_id": "execution:src/exec_cases.c:129:system",
      "kind": "call_site",
      "file": "src/exec_cases.c", "line": 7, "column": 5,
      "language": "c", "exec_api": "system",
      "status": "resolved", "reason": null,
      "interpreter": "python", "command": "python scripts/run.py",
      "arguments": [{"index": 0, "value": "python scripts/run.py",
                     "reason": null,
                     "sources": [{"file": "src/exec_cases.c", "line": 7,
                                  "name": "", "kind": "literal",
                                  "expression": "\"python scripts/run.py\""}]}],
      "definition_sources": [{"file": "src/exec_cases.c", "line": 7,
                              "name": "", "kind": "literal",
                              "expression": "\"python scripts/run.py\""}],
      "target": {"path": "scripts/run.py", "language": "python",
                 "match": "repo_relative"},
      "targets": [{"path": "scripts/run.py", "language": "python",
                   "match": "repo_relative"}],
      "evidence": {
        "call_site": {"fact_id": "execution:src/exec_cases.c:129:system",
                      "file": "src/exec_cases.c", "line": 7, "column": 5,
                      "language": "c", "exec_api": "system",
                      "boundary_reason": null},
        "target_resolution": {"fact_id": "execution:src/exec_cases.c:129:system:target",
                              "status": "resolved", "reason": null,
                              "interpreter": "python", "script": "scripts/run.py",
                              "path_basis": "repo_relative", "cwd_verified": true,
                              "command": "python scripts/run.py"},
        "asset": {"asset_digest": "<sha256>", "input_version": 3,
                  "base_generation": 1, "schema_version": 1}
      }
    }
  ],
  "relations": [],
  "pagination": {"offset": 0, "limit": null, "returned": 6, "truncated": false},
  "freshness": {"expected_input_version": 3, "input_version": 3,
                "base_generation": 1, "current_generation": 1},
  "asset": {"extension": "execution", "schema_version": 1, "input_version": 3,
            "base_generation": 1, "status": "built", "fact_count": 20,
            "relation_count": 0, "asset_digest": "<sha256>",
            "update_mode": "full_rebuild"},
  "limitations": []
}
```

`counts.total` is the number of execution sites in the same-generation asset
snapshot; `matched` applies `file` / `path_prefix` / `line` / `status` /
`site` filters; `returned` is the page size after `limit`/`offset`.
`pagination.truncated` and `limitations=["result_truncated"]` report trimming;
every returned entry keeps its complete evidence/source block.  The Fact Slice
`execution` block keeps the full envelope even when slice facts are trimmed by
`max_facts` / `max_locations` / `max_payload_bytes`, and every retained
`execution_call_site` fact carries its asset digest, argument/definition
sources and target evidence in `provenance`.

## 4. Interface examples

### CLI

```bash
provenlattice execution /repo --database /repo/.provenlattice/codegraph.db \
  --include-execution --file src/exec_cases.c --json
provenlattice status --database /repo/.provenlattice/codegraph.db \
  --include-execution --json      # adds an "execution" block to the A3 result
```

Without `--include-execution`, the new `execution` command returns
`status=disabled`, and existing commands produce their unchanged A3 payload.
Filters: `--file`, `--prefix`, `--line`, `--status resolved|candidate|unresolved`,
`--site`, `--limit`, `--offset`.

### GraphQuery

```python
from provenlattice.query import GraphQuery

with GraphQuery(database) as query:
    result = query.get_execution(include_execution=True, file="src/exec_cases.c")
```

### Fact Slice / IR / Agent-Skill

```python
from provenlattice.fact_slice import FactSliceRequest, build_fact_slice, slice_to_ir_v1
from provenlattice.evidence_projection.skill_api import (
    resolve_execution_query, resolve_fact_slice, list_skill_capabilities)

slice_value = build_fact_slice(repo, database, request=FactSliceRequest(
    "explain", {"kind": "file", "path": "src/exec_cases.c"},
    kinds=("graph",), include_execution=True))
ir_doc = slice_to_ir_v1(slice_value)       # additive "execution" block

direct = resolve_execution_query(
    repo, database, include_execution=True, file="src/exec_cases.c")
wrapped = resolve_fact_slice(
    repo, database,
    selector={"kind": "file", "path": "src/exec_cases.c",
              "include_execution": True},
    ir_version="1")
```

`slice["execution"]`, `ir_doc["execution"]` and `direct` are byte-equivalent
to the canonical `query_execution` envelope for the same filter.  IR standard
`facts`/`relations` stay empty (no execution relation is promoted to CALLS);
the additive `execution` block is the single carrier of execution status and
evidence.  Fact Slice maps each entry to an `execution_call_site` fact with
`resolution_status` equal to the entry status (`resolved` / `candidate` /
`unresolved`) and confidence `1.0` only for resolved targets.

## 5. Error handling and rollback

- `enabled=False` → `disabled`; no database existence requirement.
- Missing manifest → `not_built`; wrong generation/input version → `stale`;
  invalid/corrupt manifest or payload → `unavailable`; never raises out of
  CLI/Query/Fact Slice/Skill/IR.
- Invalid filter values (unknown `status`, non-positive `limit`, negative
  `offset`, empty path) → `failed` with the specific reason
  (`invalid_status`, `invalid_limit`, `invalid_offset`, `invalid_file`, ...).
- Unexpected asset-query exception → `failed` with
  `reason="execution_query_failed"` and the exception type in `limitations`.
- Rollback: remove/disallow `include_execution`, or stop using the `execution`
  CLI/API entry points and disable `--build-execution`; base A3 queries,
  CALLS and A2 protections are unchanged.
