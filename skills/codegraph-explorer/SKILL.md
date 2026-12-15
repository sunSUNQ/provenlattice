# CodeGraph Explorer Skill

Use the read-only Graph Explorer (`provenlattice explore`) when an Agent needs
structured facts about a repository graph: symbols, callers/callees, references,
impact, bounded subgraphs, evidence, or aggregate counts. The Explorer is the
only supported query entry: **never generate SQL** and never call sqlite
directly. Every operation is parameterized, paginated, budgeted, deterministic,
and fail-closed.

## Operation selection

| Question | Operation | Required input |
|---|---|---|
| Which symbols exist / what is this symbol's id? | `find_symbol` | `name` (or `qualified_name`) |
| Who calls this function? | `callers` | `anchor` |
| What does this function call? | `callees` | `anchor` |
| Who references this symbol? | `references` | `anchor` |
| What depends on this symbol (reverse reach)? | `impact` | `anchor` |
| What is around this symbol (nodes/edges by direction/depth)? | `neighbors` | `anchor` |
| Show a bounded local graph | `subgraph` | `anchor` |
| Get the evidence bundle for a symbol | `evidence` | `anchor` |
| How many nodes/edges match a fixed filter? | `count` | optional `node_kind`/`edge_type`/`is_test` |
| What is the distribution by kind/type/language/test? | `summary` | `by` |
| What operations/limits/relations exist? | `describe` | none |

`anchor` accepts a symbol name, qualified name, or exact `symbol:<sha>` id.
When a name matches several symbols, `find_symbol` is the disambiguation step;
`callers`/`callees`/`references`/`impact`/`subgraph`/`evidence` prefer the
definition and fail closed with `unknown_symbol`/`anchor_ambiguous` otherwise.

## Five representative tasks

```bash
# 1. Who calls foo? (production callers only by default)
provenlattice explore /repo --operation callers --anchor foo --json

# 2. Impact of a function, two reverse hops, explicit budget
provenlattice explore /repo --operation impact --anchor foo \
  --depth 2 --max-nodes 100 --max-edges 200 --json

# 3. Declaration/definition/references: find first, then inspect
provenlattice explore /repo --operation find_symbol --name timer_fn --json
provenlattice explore /repo --operation references --anchor <symbol-id> --json

# 4. Is a test mock polluting production callers? (needs S2 test markers)
provenlattice explore /repo --operation callers --anchor foo --json
provenlattice explore /repo --operation callers --anchor foo --include-test --json

# 5. A bounded subgraph around one file's symbol
provenlattice explore /repo --operation subgraph --anchor foo \
  --max-hops 2 --max-nodes 50 --json
```

Natural-language → operation mapping:

- “谁调用了 X” → `find_symbol` (get id) → `callers`.
- “X 改动影响谁” → `impact` with a bounded depth/budget.
- “X 的声明、定义、引用” → `find_symbol` → `definition` in the result (when
  present) → `references`.
- “测试 mock 是否污染生产调用” → `callers` default (production only) vs
  `--include-test`.
- “这个文件/符号附近长什么样” → `subgraph` with `--max-hops/--max-nodes`.

## Pagination and budgets

- `limit` (default 50, max 200) and `cursor` paginate a stable sorted list.
  The response includes `pagination.total/returned/next_cursor/truncated`.
- `depth` (default 1, max 3), `max_nodes` (default 100, max 1000),
  `max_edges` (default 200, max 2000), `max_hops` (default 2, max 5) bound
  traversal; truncation is explicit, never a silent partial answer.
- `edge_types` is a comma-separated allowlist (`CALLS`, `REFERENCES`, ...);
  unknown values fail with `invalid_parameter`.
- `include_test=true` includes test-code callers (requires S2 test markers);
  default answers are production-only. `include_ambiguous=true` adds
  raw-reference candidate callers for depth-1 `callers`.
- Results are deterministic: stable sort by qualified name/id or
  `(src_id,dst_id,type,id)`; repeated calls return the same page.

## Boundaries and escalation

- Read-only: the Explorer never emits INSERT/UPDATE/DELETE/ATTACH/PRAGMA and
  never accepts a SQL string. Unknown operation/argument → structured
  `failed` with `error.code`.
- Missing/stale/corrupt graph → `not_built` / `stale` / `corrupt`; run
  `provenlattice index` / `analyze --features ...` first.
- The Explorer exposes graph facts and query results. For defect candidates use
  `provenlattice defect`; for deep evidence use `evidence`/`trace-evidence`.
- S1 decl/def grouping is consumed through `callers` when the graph carries it;
  S2 test markers drive `include_test` and `is_test`/`test_role` metadata.
- Do not ask an LLM to write SQL as a fallback: that bypasses pagination,
  budgets, determinism and the read-only contract.

## Output interpretation

Every response has `version: "explorer-v1"`, `operation`, `status`, `data`, and
`query_time_ms`. A successful page carries `pagination`; a bounded traversal
also carries `truncated`. A failure is
`{"status":"failed","error":{"code":...,"detail":...}}`; treat non-`available`
statuses as an answer (“cannot prove”), not as permission to query SQL.
