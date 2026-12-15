# Execution Extension Asset Contract V1 (Issue #196 / B1)

## 1. Existing structure gaps

- `graph.py` / `incremental.py` only publish the base graph. There is no
  switch or asset contract for the execution/script extension (B2-B4), and
  no way to distinguish "disabled", "not built", "stale/unavailable" and
  "built with zero matches".
- Reusing base `nodes`/`edges`/`raw_references` for extension facts would
  pollute base CALLS/callers/callees/subgraph and `status` counts because
  graph queries read those tables without an extension switch.
- A separate database or new table requires an unreviewed schema change
  (out of scope for B1).

## 2. Minimal design

### Storage reuse (no schema change, no separate database)

- Extension facts/relations are stored in the existing derived-analysis
  tables (`analysis_nodes`, `analysis_edges`) under the reserved feature
  `execution` (same SQLite file). Base graph queries do not read these
  tables, so base CALLS/nodes/edges/status are unaffected.
- The extension manifest is stored as a JSON object under
  `repositories.metadata["execution_extension"]`. Other repository metadata
  keys are preserved.
- The manifest records:
  `extension`, `schema_version`, `input_version`, `repo_id`,
  `base_generation`, `status`, `fact_count`, `relation_count`,
  `asset_digest`, `built_at`, `update_mode`, optional cost fields.

### Fact / relation payload contract

- Fact: `{"id", "kind", "file"?, "line"?, ...}` (any JSON-serializable
  extra fields become `payload`). Examples for later stages: `call_site`,
  `command_constant`, `script_target`, `candidate_set`.
- Relation: `{"id", "kind", "src", "dst", "file"?, ...}`.
- IDs are unique and sorted deterministically; the manifest digest covers
  the canonical sorted content. Every stored row also carries `repo_id`.

### Independent switches (default OFF)

- Build switch: `full_index(..., build_execution=False)`,
  `incremental_update(..., build_execution=False)`, plus optional
  `execution_provider` / `execution_input_version`; CLI build entry:
  `provenlattice index <repo> --build-execution` /
  `provenlattice update <repo> --build-execution` (default off).
- Query switch: `query_execution_assets(database, enabled=False)` /
  `execution_assets_status(...)`. Query never builds and opens SQLite
  read-only.
- Default-off behavior is byte-compatible with the base graph: no
  extension rows, manifest, or extra result key are produced.

### Status contract

| status | meaning |
|---|---|
| `disabled` | query switch off (no assets read) |
| `not_built` | query on but no manifest/repository/database |
| `stale` | manifest input_version or base_generation mismatch |
| `unavailable` | other-repo manifest, incompatible manifest, missing tables, corrupt/tampered assets |
| `built_empty` | built successfully with zero facts/relations |
| `ready` | built successfully with at least one fact/relation |

## 3. Compatibility

- Base API defaults unchanged; existing rows/queries/status ignore the
  reserved analysis feature.
- Reuses `analysis.py`'s schema automatically on build; read-only query
  checks `sqlite_master` and never creates tables.
- `CALL_KIND_VERSION=5` and base resolver semantics unchanged.

## 4. Failure isolation and atomicity

- Extension facts + manifest are published in one transaction; a failed
  provider or publish rolls back fully. Base graph is already committed
  before extension build, and extension failure is returned as
  `result["execution"] = {"status": "failed", ...}` without raising.
- Partial/corrupt assets are detected by count + digest verification and
  return `unavailable` with no facts. Non-dict payloads, malformed JSON,
  non-integer manifest fields and non-`built` manifest status all fail
  closed (`asset_payload_corrupt` / `manifest_invalid` /
  `manifest_not_ready`) and never raise out of a query or base update.
- Other-repo or wrong-generation manifests return `unavailable`/`stale`
  with no facts. The owning repository is resolved from the current base
  snapshot tables (not an arbitrary `repositories` row), so a database that
  was later re-indexed from another path cannot serve the previous repo's
  assets; publish also verifies the current base owner.

## 5. Incremental invalidation and recovery

- Whenever the base graph generation changes, B1 conservatively rebuilds the
  full extension asset set in one transaction and reports
  `update_mode="full_rebuild"` plus provider/total cost (safe fallback:
  call sites/constants/targets/candidate sets all live in the extension
  snapshot).
- No-change `update` with the build switch on reuses fresh assets
  (`reused=True`, cost 0) or builds once if assets are missing/stale.
- Base updates with the build switch off leave the manifest on the old
  generation; query returns `stale` and never serves old facts. Re-enabling
  build later rebuilds for the current generation (including via the
  no-change fast path).
