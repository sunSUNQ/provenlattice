# PL-06 Composite Task Ambiguity Dedup Contract (#234)

Additive behavior contract for `query._composite_task`. The retrieval
(`pl-01-retrieval-v1`), context-budget (`pl-03-context-budget-v1`) and
composite (`pl-02-composite-query-v1`) envelopes otherwise keep their existing
fields, types and semantics.

## Identity normalization rule

`_ambiguity_identity(candidate, group)` computes one deterministic key:

- If a non-empty `symbol_id` is present (trimmed and NFC-normalized), the key is
  `("symbol_id", normalized_symbol_id)`. `symbol_id` takes priority; the same
  symbol fact appearing through multiple ambiguity groups, names or sources
  merges to one record.
- Without a `symbol_id`, the key is
  `("location", normalized_qualified_name_or_name, normalized_kind, normalized_file, normalized_start_line, normalized_end_line)`.
  Text fields are NFC-normalized and trimmed, `file` normalizes `\\` to `/`
  (matching PL-01/PL-03), and line values normalize numeric text to integers.
  Different qualified names/kinds/files/declaration positions stay independent;
  short names or paths alone never merge candidates.

No identity key depends on iteration order, timestamps, random values or graph
row order.

## Merge and retained fields

For every identity the wrapper merges all occurrences in memory (no new
retrieval, graph probe, file read, cache or persistence). Existing task
`ambiguous[]` fields keep their order, names, types and meaning:

`symbol_id`, `name`, `kind`, `qualified_name`, `source` (`"retrieval"`),
`status` (`"ambiguous"`).

By Owner decision
(https://github.com/sunSUNQ/issue-pilot/issues/234#issuecomment-8241248158),
five additive fields are appended to each retained record:

- `file`: normalized repository-relative path or `null`;
- `start_line`, `end_line`: integers or `null`;
- `names`: sorted unique names merged for the identity (including the
  canonical `name`);
- `sources`: sorted unique source labels merged from input ambiguity
  groups/candidates and the matching retrieval candidate (`source`,
  `entry_source`, plus explicit `sources`/`term`/`origin` metadata when
  present; always includes `"retrieval"`).

Canonical values are chosen deterministically (candidate values over group
fallbacks, then normalized lexicographic/numeric order); missing optional
fields are filled from any merged occurrence. Records are emitted in a stable
sort order: `qualified_name`, `symbol_id`, `kind`, `file`, `start_line`,
`end_line`, `name`.

Equivalence and byte properties:

- Duplicate occurrences of the same identity add no extra ambiguity record and
  no extra bytes; group/candidate order permutations serialize identically.
- Distinct `symbol_id`s, and location identities differing in
  qualified_name/kind/file/start_line/end_line, are never merged.
- `status` continues to mirror the retrieval status mapping unchanged;
  ambiguous facts are never promoted to available or graph facts.

## Continuation and budget authority

- Continuation navigation keeps the existing command contract. For
  `status == "ambiguous"`, `definition` entries are generated once per unique
  merged/group name (sorted deterministically, bounded by `limit`), so
  duplicate groups do not duplicate navigation entries.
- PL-03 remains the sole budget, crop, slice, pagination, continuation,
  minimum-legal-response and primary-identity authority. The deduplicated
  `ambiguous` list is measured by the existing `final_view` path on the
  complete final object; default `context_budget=6000`, final-object fixed
  point, `budget_insufficient`/`budget_forced_minimal`, `minimum_legal_bytes`,
  `budget.exception`, truncation and continuation fields are untouched.
- Candidates, source slices and PL-03 counts are not changed: PL-04 discovery
  and PL-05 fusion/diversity results remain intact.

## Behavior, compatibility, byte and rollback impact

- Actual behavior change: duplicate ambiguity records from multiple
  groups/names/sources collapse into one record carrying merged `names` and
  `sources`; task records also expose `file`/`start_line`/`end_line` and skip
  redundant continuation names.
- Byte impact: a single record carries the additive location/name/source
  fields; repeated duplicate occurrences cost zero additional ambiguity bytes.
  Budget enforcement remains on the complete final object.
- Compatibility: additive only; no existing field is deleted, renamed or
  retyped and existing consumers can ignore the new fields without migration.
  Retrieval output, task-context V0, composite symbol mode and CLI defaults are
  unchanged.
- Rollback: revert the `_merge_task_ambiguity` helper and its single call in
  `_composite_task`; no data migration, cache or external state is involved.
