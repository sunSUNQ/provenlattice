# PL-05 hybrid fusion diversity contract (additive to pl-01-retrieval-v1)

Scope: `src/provenlattice/retrieval.py` fusion/selection only (`_fuse` and
private helper functions). Parser, Resolver, symbol identity, storage schema,
text index, `context_budget.py`, `query.py` PL-02 views, and CLI defaults are
unchanged. No public JSON fields or `fusion_stats` keys are added, removed,
or renamed.

## Unit identity and graph+text merging

- RRF remains uniform `k=60`; units are graph candidates, text-only file
  candidates, and graph units whose normalized file matches a text BM25 hit.
- Graph units are deduplicated by exact identity:
  `(symbol_id, normalized_file, start_line, end_line, kind)` when a
  `symbol_id` exists, or `(file, start_line, end_line, kind, name)` for
  location-only graph candidates (e.g. path files). Different `symbol_id` or
  different declaration location is never merged; duplicate exact graph
  identities merge their `entry_source` and are scored once.
- Text candidates are keyed by normalized file; the first (best) text rank is
  kept and duplicate text file entries do not add extra units or scores.
- A text unit whose normalized file already carries graph units contributes
  its RRF score once to each graph unit on that file and folds its
  `text_windows` into those units (`source="graph+text"`); it is not emitted
  as a separate text unit. Text-only files keep `source="text"`,
  `symbol_id=None`, and their file-level `text_evidence`/windows. Path/weak
  graph candidates never invent a `symbol_id` or location.

## Representative protection and quota

- Text BM25-hit files: one deterministic representative per hit file is
  selected from the best high-value graph unit on that file if present, else
  the best graph/path unit or the text unit. Text protection is bounded by
  `limit`; when there are more protected candidates than slots, truncation is
  deterministic in unified RRF order.
- High-value graph candidates: graph definition/declaration symbols with a
  concrete `symbol_id` (definition source tags `c0_exact`, `derived_*`,
  `db_*`, `definition`/`declaration`/`symbol`, or plain graph symbols without
  a weak/path marker). Path file candidates and `weak_raw_reference`
  candidates are excluded. Protected graph selection visits one high-value
  representative per distinct file first, then additional same-file
  high-value symbols, in RRF order, subject to `limit` and the per-file quota.
- Text and graph protection share the `limit` budget: the graph file reserve
  is `min(number of graph file representatives, max(1, limit // 2))` when
  both text hits and high-value graph candidates exist; unused reserve flows
  to the other category and remaining slots.
- Per-file quota is `max(1, ceil(limit / 2))` (equivalently
  `(limit + 1) // 2`) for normalized files. While another file still has
  unselected candidates under its quota, a file at quota is skipped; once no
  other under-quota file has remaining candidates, remaining slots are filled
  in unified RRF order to avoid starving single-file requests.
- Remaining slots are always filled from unselected units by unified RRF
  order: score descending, name ascending, normalized path ascending, then
  identity keys (`start_line`, `end_line`, `kind`, `symbol_id`). No random
  source quota or hard-coded filename is used. Final candidates are ordered by
  the same key and assigned sequential `rank` values.

## Evidence, compatibility and stats

- `text_evidence` stays file-level; `graph_facts` stays symbol-level; a
  text-only file candidate is never promoted to `graph_facts`, and no
  candidate is synthesized to fill protection slots.
- `RetrievalCandidate` and its `to_dict()` keys are unchanged.
- `fusion_stats` retains its existing keys and semantics: `units_total` is
  the deduplicated pre-limit unit count, `units_final` the selected count,
  `lost_after_fusion = units_total - units_final`,
  `only_graph + only_text + both == units_final`, `dedup_pairs == both`, and
  `rrf_k == 60`. No new stats keys are introduced.
- Single `identifier`, `path`, `text` modes and empty/no-hit inputs keep their
  existing source markers, text windows, and status behavior; diversity only
  changes selection when more units exist than `limit`.

## Rollback

Reverting this PR restores the #229 RRF ordering behavior in `retrieval.py`;
no data migration or persistence cleanup is required.
