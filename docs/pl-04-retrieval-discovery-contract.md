# PL-04 retrieval name discovery contract (additive to pl-01-retrieval-v1)

Scope: `src/provenlattice/retrieval.py` only (task-level candidate discovery,
request-scoped probe reuse, match-level ordering, bounded same-name ambiguity,
and actual probe counting). Parser, Resolver, symbol identity, storage schema,
text index, `context_budget.py`, and `query.py` PL-02 views are unchanged.

## Request-scoped semantic probe cache

- One cache per `hybrid_retrieve` / `GraphQuery.retrieve` call; never shared
  across requests, persisted, or externally stored.
- Cache keys include probe type (`definition` vs `raw_reference`), normalized
  name (Unicode NFC + surrounding whitespace strip; case is preserved so
  distinct case-sensitive symbols are never merged), the representative raw
  name passed to the engine, graph snapshot (`graph_generation` and
  `base_commit`), and query parameters (`match` mode and `limit` for
  `raw_references`).
- Same normalized name forms one probe target before probing. Repeated
  semantic inputs reuse the cached outcome without calling the engine and
  without consuming the derived probe budget.
- DB discovery (`discover_names`) merges exact_ci / prefix / substring /
  component rows by normalized name before probing and keeps every matched
  level. Targets are ordered by best level (`exact` > `prefix` > `substring`
  > `component`), then normalized name and raw name; duplicates never consume
  a second probe or candidate slot. `discover_names` keeps the legacy
  `name`/`match_kind` keys (best raw mode) and adds `normalized_name`,
  `match_kinds`, `raw_match_kinds`, `best_match_kind`.

## Ordering

Graph candidates are ordered by best match level, c0 exact priority within a
level, then name / file / start_line / end_line / symbol_id. Candidate
identity is `symbol_id`; when a symbol_id is unavailable, the fallback identity
is the declaration location (name, kind, file, lines). No longest-name
priority is applied. RRF fusion remains the unchanged PL-01 contract.

## Additive output fields

All existing `pl-01-retrieval-v1` fields keep their names, types, and meaning;
new keys are optional for callers to read and safe for callers to ignore.

- `name_discovery` (top-level list, always present): one record per unique
  probe target.
  - `probe_type`: `definition` | `raw_reference`
  - `name`, `normalized_name`
  - `sources`: list of `{term_id, term, origin, match_kinds, raw_match_kinds}`
    covering every c0, derived direct, DB-discovered, or weak raw-reference
    source that reached the target
  - `match_kinds`, `raw_match_kinds`, `best_match_kind`
    (`exact`/`prefix`/`substring`/`component`)
  - `probe`: `{executed, cache_hits, budgeted, skipped_by_budget}`
  - `status`: definition `hit`/`not_found`/`skipped_by_budget`; raw reference
    `hit`/`unresolved`/`not_found`/`skipped_by_budget`
  - `result`: bounded summary of the chosen definition or raw-reference
    symbols, or `null` for a miss
- `ambiguity[]` groups add `candidate_count`, `truncated`, and `cap`
  (`AMBIGUITY_CANDIDATE_CAP = 8`); `candidates` is deterministically sorted
  and capped at `cap`, and retained entries keep `symbol_id`, `kind`,
  `qualified_name` plus optional `file`, `start_line`, `end_line`. Consumers
  that need the full size read `candidate_count`; `candidates` may be shorter
  than `candidate_count` when `truncated` is true.
- `query_counts`: `graph_probes` now reports actual underlying
  `get_definition` + `get_raw_references` calls (c0 and derived). Added keys:
  `graph_probes_definition`, `graph_probes_raw_reference`,
  `graph_probe_cache_hits`, `graph_probe_budget`,
  `graph_probe_budget_used`, `graph_probe_budget_exhausted`.
  `DERIVED_QUERY_BUDGET` (default 80) bounds executed derived probes
  (definition + weak raw-reference); c0 probes are exempt; cache hits are
  free; exhaustion stops further derived probing deterministically.
  `candidate_limit` never changes probing and probing never changes
  `candidate_limit`.

## Candidate / graph_fact separation

- Text and weak raw-reference candidates never enter `graph_facts`.
- A definition candidate without a `symbol_id`, an ambiguous definition's
  chosen primary candidate, and unresolved definitions are delivered as
  candidates (when resolvable) but are never promoted to `graph_facts`.
  Previously an ambiguous chosen primary was emitted as a fact; PL-04 removes
  that promotion to preserve unresolved/ambiguous semantics.
- `status` mapping is unchanged: candidates -> `available`, ambiguity without
  candidates -> `ambiguous`, otherwise `empty`.

## Migration and rollback

No migration or caller change is required. PL-02 (`composite_query` task
mode) and PL-03 (`context_budget`) continue consuming `candidates`,
`graph_facts`, `ambiguity`, `status`, and existing fields; extra keys are
ignored by their navigation/digest contracts. The only observable tightening
is the bounded `ambiguity[].candidates` list (previously unbounded) and the
removal of ambiguous chosen primaries from `graph_facts`. Reverting the
retrieval module changes restores the prior #229 behavior without data
migration.
