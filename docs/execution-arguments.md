# Command arguments in execution assets

Opt in with `provenlattice index <repo> --build-execution` or
`provenlattice update <repo> --build-execution`. Both defaults remain off.
Read the snapshot separately with the existing Python API.

```python
from provenlattice.execution_assets import query_execution_assets

result = query_execution_assets(database, enabled=True)
if result["status"] == "ready":
    for fact in result["facts"]:
        if fact["kind"] == "call_site":
            site = fact["payload"]
            print(fact["file"], fact["line"], site["exec_api"], site["arguments"])
else:
    print(result["status"], result["reason"])
```

Only `built_empty` reports an empty built snapshot. Disabled, missing, stale
and unavailable assets do not establish absence. Input version 2 invalidates
the version 1 placeholder. Rebuild with the switch on, even if code is unchanged.
A supplied custom provider still replaces the default extractor.

## Site and argument fields

Each `call_site` records a repository-relative file, one-based start line,
one-based byte column, language and `exec_api`. Ordered `arguments` use zero-based
indices. A command string remains one argument. A Java array or varargs list
retains separate entries. Only the command operand of `popen` or `Runtime.exec`
is included. File modes, environment and working directory are excluded.

Each argument carries a string `value` or null, a diagnostic `reason` for unknown
values, and `sources` with file, line, name, kind and initialization expression.
The site-level `boundary_reason` summarizes the first unknown component.
For example, a Java builder containing a constant interpreter and a method
parameter retains the interpreter and marks the second operand
`runtime_parameter`. Inspect the per-argument reasons for the full list.
Source expressions are capped at 512 characters, and long origin chains are
bounded. Command literals may contain sensitive values. Treat enabled assets
with the same access controls as source files.

## Static scope

- C and C++ support direct `system`, `std::system` and `popen` calls. Simple
  string references, adjacent literals, C++ string addition and `c_str()`
  are recognized. Bounded ASCII `snprintf` supports only proven local array
  sizes, `%s` operands and `%%`. A fully known result must fit with its
  terminator. When a substitution is unknown, only the ASCII bytes before
  the first gap that fit within the bound minus one are proven.
  For C++ addition the extractor requires a recognized `std::string`
  operand to retain a partial prefix, since adding an integer to a string
  literal can advance a pointer.
  In these partial cases the raw argument can carry `static_prefix`.
  Its `value` stays null. The reason and sources identify the unknown input,
  and later literals cannot complete an earlier unknown token.
  For a single `system` operand containing adjacent string literals and
  identifiers, the extractor records `macro_reference` and, when available,
  `macro_definition` sources. It accepts a preceding unconditional object
  macro defined as one plain, unescaped string in this file. Unknown or
  unsupported replacements keep the site and literal sources with a null
  value. Includes and opaque directives invalidate prior bindings. This
  narrow syntax check does not run a preprocessor. Rebuild existing
  execution assets with `index --build-execution` to refresh old sites.
- Java supports `Runtime.getRuntime().exec(...)`, direct local runtime aliases
  and `ProcessBuilder.start()` on direct or locally initialized builders.
  Creating a builder alone produces no site.
- This is a file-local syntax pass. It does not execute input, expand shell
  expressions, infer paths, resolve targets, follow arbitrary aliases, or
  perform compiler-level overload resolution. Reassignment, unknown input,
  external configuration and unsupported expressions are kept as unknown.
  Macro expansion, arbitrary mutations through pointers and interprocedural
  flow are outside this model.
- The extractor rereads supported files only when building the extension.
  It verifies each scanned content hash and rejects changed inputs. A base
  generation change uses the B1 full-extension rebuild. Base CALLS and their
  resolution are unchanged. Disable both switches to stop use.

See `docs/execution-targets.md` for the B3 script target resolution
(`target_resolution` facts) layered on top of these call sites.
