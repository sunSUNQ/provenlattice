# Graph Upgrade: call_kind_version 4 → 5

`CALL_KIND_VERSION = 5` (introduced by A1) rejects cross-language CALLS
bindings that lack language/linkage evidence. Graphs built with version 4
may still persist those wrong CALLS edges and resolved raw references.

## Freshness contract

Every File node stores its parser/resolver stamps in metadata:

- `metadata.parsed.call_kind_version`
- `metadata.parsed.parser_facts_version`

A graph is **fresh** only when every File node records the current values
(and the files table and File nodes agree). Any missing, mixed, or old stamp
is stale.

Read-only access fails closed with a `StaleGraphError` whose message reports
the observed/expected versions and asks you to upgrade. The CLI returns a
structured failure (`error.code = "stale_graph"`) instead of graph facts.

Diagnostics:

```bash
provenlattice status <repo> --json
```

On a stale database `data.freshness` reports `fresh: false`,
`upgrade_required: true`, observed versions, stale file count, and the
remediation command. `provenlattice task-context`, `analysis`, `defect`, and
`java-semantic --mode full` merge audits likewise refuse a stale L1 graph.

## Upgrade

With the source tree unchanged, a normal update migrates the whole graph in
one transaction and increments the generation:

```bash
provenlattice update <repo> --database <db>
```

The update path re-parses every file whose cached version is stale,
re-resolves all references with version 5, removes the rejected edges, and
replaces the snapshot atomically (mode `incremental`, generation + 1). On a
large migration the per-table write ratio exceeds the local-write threshold,
so the full snapshot replace path is used. The old database is not modified
until the write transaction commits.

If `update` reports a missing parser cache or integrity mismatch, rebuild
with:

```bash
provenlattice index <repo> --database <db>
```

A second `update` after a successful migration takes the no-change fast path
(`changed: false`, generation unchanged). A failed or interrupted migration
rolls back and can be retried; the database remains on the old generation
until a retry succeeds.

## Rollback

Restore the pre-upgrade database backup together with the matching program
version. Do not serve a version-4 database with version-5 code, or a
version-5 database with version-4 code; the freshness stamps must match.
