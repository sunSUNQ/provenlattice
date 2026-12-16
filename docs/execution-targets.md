# Script target resolution in execution assets

Building the execution extension (`provenlattice index <repo>
--build-execution`) now emits a `target_resolution` fact for every
`call_site`, in addition to the B2 command-argument facts. Reading the
snapshot is unchanged:

```python
from provenlattice.execution_assets import query_execution_assets

result = query_execution_assets(database, enabled=True)
if result["status"] == "ready":
    for fact in result["facts"]:
        if fact["kind"] == "target_resolution":
            payload = fact["payload"]
            print(fact["file"], fact["line"], payload["status"],
                  payload["interpreter"], payload["target"])
```

The association is fact-only. No `CALLS` relation is produced, and base
graph queries, counts and resolution are untouched.

## Resolution states and reasons

Each resolution carries a three-level `status` and, when not `resolved`, a
controlled `reason`:

| status | reason | meaning |
|---|---|---|
| `resolved` | — | a single, uniquely matched in-repo target; the path carries a directory and is verifiable against the repo root or the source file's directory |
| `candidate` | `ambiguous` | a directory-qualified path matches more than one in-repo file |
| `candidate` | `ambiguous_cwd` | a bare basename (no directory) matches more than one in-repo file |
| `candidate` | `unknown_cwd` | a bare basename matches exactly one in-repo file, but the working directory is unverifiable |
| `unresolved` | `dynamic` | the command is a runtime parameter or otherwise not statically known |
| `unresolved` | `external_config` | the command comes from `getenv` / external configuration |
| `unresolved` | `external` | an absolute path that resolves outside the repository |
| `unresolved` | `not_in_repo` | a directory-qualified path with no in-repo match |
| `unresolved` | `unsupported` | a non-script command shape (plain command, flags, no script argument) |

## Interpreter vs. argument

The `interpreter` field records the program token when it is `python`,
`python3`, `sh` or `bash`; the following token is the script argument. For
`system`/`popen`/`std::system` and `Runtime.exec(String)` the single argument
is split as a shell command line. `Runtime.exec(String[])` and
`ProcessBuilder.start()` are already argument lists, so their first element is
the program and the second the script. A program that is itself a script path
is resolved directly with no interpreter.

## Path basis

`target` (for `resolved`) and `targets` (the candidate set) carry
`{"path", "language", "match"}`; `match` is `repo_relative`, `source_relative`,
`repo_absolute` or `basename`. The `evidence` block records the statically
known `command`, the `path_basis` and whether the working directory was
verifiable (`cwd_verified`). A bare basename never resolves, because the
working directory cannot be verified.

## Script inventory

Shell files (`.sh`, `.bash`) are not part of the base graph scan. They, plus
`.py` files, are discovered only while building the extension
(`scan_script_inventory`), using the same ignored directories as the base
scan. The default scan is unchanged.

## Static scope

- Only statically known commands are resolved. Runtime input, `getenv`,
  out-of-repo absolute paths and ambiguous basenames are kept
  candidate/unresolved with a reason; no path is guessed.
- Shell pipes, redirection, `-c`, variable expansion and command substitution
  are not parsed and fall back to `unsupported`.
- Bumping `EXECUTION_INPUT_VERSION` to 3 invalidates version-2 assets; rebuild
  with the switch on, even if code is unchanged.

See also `docs/execution-arguments.md` for the underlying call-site and
argument model, and `docs/execution-query.md` for the B4 read surfaces
(CLI, GraphQuery, Fact Slice, IR, Agent/Skill) over these facts.
