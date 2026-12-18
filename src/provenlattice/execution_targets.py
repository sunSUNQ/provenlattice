"""B3: resolve opt-in command execution sites to in-repo script targets.

This module extends the B2 ``call_site`` facts produced by
:mod:`provenlattice.execution_arguments` with a ``target_resolution`` fact per
site. The resolution is strictly path-based and never executes input: it takes
the proven program and script tokens of each call site, distinguishes the interpreter
from the script argument per execution API, and resolves the script path
against an opt-in in-repo script inventory (Python and Shell files).

Three states are recorded, each with a controlled reason:

- ``resolved`` — a single, uniquely matched in-repo target whose path carries a
  directory and is verifiable against the repository root or the source file's
  directory.
- ``candidate`` — a non-empty, well-founded candidate set that cannot be
  promoted to a unique target: ``ambiguous`` (multiple directory-qualified
  matches), ``ambiguous_cwd`` (bare basename with multiple matches) or
  ``unknown_cwd`` (bare basename with a single match).
- ``unresolved`` — no in-repo target: ``dynamic`` (runtime input or an
  otherwise unknown command), ``external_config`` (``getenv``), ``external``
  (an out-of-repo absolute path), ``not_in_repo`` (a qualified path with zero
  matches) or ``unsupported`` (a non-script command shape).

No ``CALLS`` relation is produced; the target association lives in the fact
payload only.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from .scanner import IGNORED_DIRS

# Script languages recognized in the opt-in inventory. Shell files are not part
# of the base graph scan, so they are discovered only when the execution
# extension is built (``--build-execution``); the default scan is unchanged.
SCRIPT_EXTENSIONS = {
    ".py": "python",
    ".sh": "shell",
    ".bash": "shell",
}

# Interpreters understood as "program" tokens: the following token is the
# script argument. Anything else is treated as a direct program path.
INTERPRETERS = {"python", "python3", "sh", "bash"}

# Execution APIs whose single argument is a full shell command line.
_SHELL_APIS = {"system", "std::system", "popen"}

_STATUS_RESOLVED = "resolved"
_STATUS_CANDIDATE = "candidate"
_STATUS_UNRESOLVED = "unresolved"

# Reasons for candidate / unresolved sites (resolved sites carry ``None``).
_REASON_AMBIGUOUS = "ambiguous"
_REASON_AMBIGUOUS_CWD = "ambiguous_cwd"
_REASON_UNKNOWN_CWD = "unknown_cwd"
_REASON_DYNAMIC = "dynamic"
_REASON_EXTERNAL_CONFIG = "external_config"
_REASON_EXTERNAL = "external"
_REASON_NOT_IN_REPO = "not_in_repo"
_REASON_UNSUPPORTED = "unsupported"

# Map a B2 argument ``reason`` (unknown value) onto a resolution reason.
_VALUE_REASONS = {
    "external_config": _REASON_EXTERNAL_CONFIG,
}


def scan_script_inventory(root: Path) -> dict[str, str]:
    """Opt-in in-repo script inventory: ``posix relative path -> language``.

    Mirrors :func:`provenlattice.scanner.scan_repository` (same ignored
    directories) but covers only Python and Shell files, including ``.sh``
    which the base graph does not scan. Called only while building the
    execution extension.
    """
    root = root.resolve()
    inventory: dict[str, str] = {}
    for path in root.rglob("*"):
        if any(part in IGNORED_DIRS for part in path.relative_to(root).parts[:-1]):
            continue
        if not path.is_file():
            continue
        language = SCRIPT_EXTENSIONS.get(path.suffix)
        if language is None:
            continue
        inventory[path.relative_to(root).as_posix()] = language
    return inventory


def script_inventory_digest(root: Path) -> str:
    """Stable digest of the opt-in script inventory (paths + languages).

    Shell files are not part of the base graph scan, so a base-only
    ``incremental_update`` cannot see ``.sh``/``.bash`` additions, removals or
    renames.  Recording this digest in the extension manifest lets the
    no-change reuse path invalidate the extension when the target inventory
    changes, while unchanged inventory keeps the zero-cost reuse.
    """
    inventory = scan_script_inventory(root)
    canonical = json.dumps(
        sorted(inventory.items()), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _posix_basename(path: str) -> str:
    return path.rsplit("/", 1)[-1]


def _posix_dirname(path: str) -> str:
    return path.rsplit("/", 1)[0] if "/" in path else ""


def _join_posix(base: str, rel: str) -> str:
    rel = rel.strip("/")
    return f"{base.rstrip('/')}/{rel}" if base else rel


def _normalize_script(token: str) -> str | None:
    token = token.strip()
    if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'":
        token = token[1:-1]
    token = token.replace("\\", "/")
    while token.startswith("./"):
        token = token[2:]
    token = token.rstrip("/")
    return token or None


def _is_absolute(path: str) -> bool:
    return path.startswith("/") or (len(path) >= 2 and path[1] == ":")


def _looks_like_script(token: str) -> bool:
    return "/" in token or any(token.endswith(ext) for ext in SCRIPT_EXTENSIONS)


def _target(path: str, language: str, match: str) -> dict:
    return {"path": path, "language": language, "match": match}


_PLAIN_WORD = re.compile(r"[ \t]*([A-Za-z0-9_./+-]+)[ \t]+")


def _prefix_tokens(prefix: str) -> list[str] | None:
    """Read only complete, plain shell words before the first unknown byte."""
    program = _PLAIN_WORD.match(prefix)
    if not program or program[1].endswith("/"):
        return None
    if program[1] not in INTERPRETERS:
        return [program[1]]
    script = _PLAIN_WORD.match(prefix, program.end())
    return [program[1], script[1]] if script and not script[1].endswith("/") else None


def _command_tokens(api: str, arguments: list[dict]) -> tuple[list[str] | None, str | None]:
    """Return known tokens and the first unknown reason, even for partial commands."""
    values = [arg.get("value") for arg in arguments]
    if not values:
        return None, _REASON_UNSUPPORTED
    if api in _SHELL_APIS or (api == "Runtime.exec" and len(values) == 1):
        if values[0] is not None:
            return values[0].split(), None
        prefix = arguments[0].get("static_prefix", "") if api in _SHELL_APIS else ""
        return _prefix_tokens(prefix), arguments[0].get("reason") or _REASON_DYNAMIC

    # An argv element cannot extend the preceding path. Never skip an
    # unknown element to find a plausible script later in the array.
    if None in values:
        gap = values.index(None)
        reason = arguments[gap].get("reason") or _REASON_DYNAMIC
        required = 2 if values[0] in INTERPRETERS else 1
        if gap < required:
            return None, reason
        # argv has no shell quoting. Do not strip meaningful characters
        # from a path to manufacture a match for a partial command.
        script = values[required - 1]
        if script != script.strip() or script.startswith(("'", '"')) or script.endswith("/"):
            return None, reason
        return values[:required], reason
    return [str(value) for value in values], None


def _map_value_reason(reason: str | None) -> str:
    return _VALUE_REASONS.get(reason or "", _REASON_DYNAMIC)


def _resolve_script(script: str, inventory: dict[str, str], source_dir: str):
    """Resolve a normalized script token against the inventory.

    Returns ``(status, reason, target, targets, path_basis, cwd_verified)``.
    """
    if _is_absolute(script):
        # An in-repo absolute path is expressed relative to the repository
        # root; anything else is out-of-repo.
        rel = script.replace("\\", "/")
        if len(rel) >= 2 and rel[1] == ":":  # Windows drive prefix
            rel = rel[2:]
        rel = rel.lstrip("/")
        if rel in inventory:
            target = _target(rel, inventory[rel], "repo_absolute")
            return _STATUS_RESOLVED, None, target, [target], "repo_absolute", True
        return _STATUS_UNRESOLVED, _REASON_EXTERNAL, None, [], None, True

    if "/" in script:
        candidates = {}
        if script in inventory:
            candidates[script] = "repo_relative"
        source_rel = _join_posix(source_dir, script)
        if source_rel != script and source_rel in inventory:
            candidates[source_rel] = "source_relative"
        if len(candidates) == 1:
            path, match = next(iter(candidates.items()))
            target = _target(path, inventory[path], match)
            return _STATUS_RESOLVED, None, target, [target], match, True
        if len(candidates) > 1:
            targets = sorted(
                (_target(path, inventory[path], match) for path, match in candidates.items()),
                key=lambda item: item["path"],
            )
            return _STATUS_CANDIDATE, _REASON_AMBIGUOUS, None, targets, None, True
        return _STATUS_UNRESOLVED, _REASON_NOT_IN_REPO, None, [], None, True

    # Bare basename: the working directory is not verifiable.
    matches = sorted(path for path in inventory if _posix_basename(path) == script)
    if not matches:
        return _STATUS_UNRESOLVED, _REASON_NOT_IN_REPO, None, [], None, False
    targets = [
        _target(path, inventory[path], "basename") for path in matches
    ]
    if len(matches) > 1:
        return _STATUS_CANDIDATE, _REASON_AMBIGUOUS_CWD, None, targets, None, False
    return _STATUS_CANDIDATE, _REASON_UNKNOWN_CWD, None, targets, None, False


def resolve_site(site: dict, inventory: dict[str, str]) -> dict:
    """Produce a ``target_resolution`` fact for one B2 ``call_site``."""
    site_id = site["id"]
    api = site["exec_api"]
    tokens, reason = _command_tokens(api, site.get("arguments", []))
    # The repository/source directory model cannot establish an explicit
    # Java working directory. Preserve the site without guessing a target.
    if site.get("cwd_override"):
        tokens, reason = None, _REASON_DYNAMIC
    command = None if tokens is None or reason else " ".join(tokens)

    base = {
        "id": f"{site_id}:target",
        "kind": "target_resolution",
        "file": site.get("file"),
        "line": site.get("line"),
        "api": api,
        "site": site_id,
    }

    if tokens is None:
        reason = _map_value_reason(reason)
        return {
            **base,
            "status": _STATUS_UNRESOLVED,
            "reason": reason,
            "interpreter": None,
            "script": None,
            "target": None,
            "targets": [],
            "evidence": {"command": command, "path_basis": None, "cwd_verified": False},
        }
    if not tokens:
        return {
            **base,
            "status": _STATUS_UNRESOLVED,
            "reason": _REASON_UNSUPPORTED,
            "interpreter": None,
            "script": None,
            "target": None,
            "targets": [],
            "evidence": {"command": command, "path_basis": None, "cwd_verified": False},
        }

    program = tokens[0]
    if program in INTERPRETERS:
        interpreter = program
        script_token = tokens[1] if len(tokens) > 1 else None
    else:
        interpreter = None
        script_token = program

    if script_token is None or script_token.startswith("-"):
        return {
            **base,
            "status": _STATUS_UNRESOLVED,
            "reason": _REASON_UNSUPPORTED,
            "interpreter": interpreter,
            "script": None,
            "target": None,
            "targets": [],
            "evidence": {"command": command, "path_basis": None, "cwd_verified": False},
        }

    script = _normalize_script(script_token)
    if script is None or script.startswith("-") or not _looks_like_script(script):
        return {
            **base,
            "status": _STATUS_UNRESOLVED,
            "reason": _REASON_UNSUPPORTED,
            "interpreter": interpreter,
            "script": script,
            "target": None,
            "targets": [],
            "evidence": {"command": command, "path_basis": None, "cwd_verified": False},
        }

    source_dir = _posix_dirname(site.get("file") or "")
    status, resolve_reason, target, targets, path_basis, cwd_verified = _resolve_script(
        script, inventory, source_dir
    )
    return {
        **base,
        "status": status,
        "reason": resolve_reason,
        "interpreter": interpreter,
        "script": script,
        "target": target,
        "targets": targets,
        "evidence": {
            "command": command,
            "path_basis": path_basis,
            "cwd_verified": cwd_verified,
        },
    }


def resolve_targets(call_sites: list[dict], inventory: dict[str, str]) -> list[dict]:
    """Add a ``target_resolution`` fact for every call site."""
    return [resolve_site(site, inventory) for site in call_sites]


def extract_execution_targets(root: Path, sources) -> tuple[list, list]:
    """Default execution extractor: B2 call sites plus B3 target resolution.

    Returns ``(facts, relations)`` with ``relations`` always empty: target
    association is fact-only and never minted as a ``CALLS`` relation.
    """
    from .execution_arguments import extract_execution_arguments

    call_sites = extract_execution_arguments(sources)
    inventory = scan_script_inventory(root)
    resolutions = resolve_targets(call_sites, inventory)
    return call_sites + resolutions, []
