#!/usr/bin/env python3
"""Permanent install-artifact resource regression for Issue Pilot #228.

The three public Evidence Projection JSON Schemas are contract resources, not
code.  They live in ``src/provenlattice/evidence_projection/schema/`` and must
be reachable through the standard ``importlib.resources`` interface after a
*real* standard installation -- not merely because the source checkout happens
to contain them.

This script is deliberately not a unit test: it builds and installs real
distributions.  It is driven by ``tests/test_package_resources.py``, which the
ordinary full-suite CI job discovers, so the regression is permanent on both
platforms without changing the workflow file:

    python -m pip install build
    python tests/verify_package_resources.py

It verifies, for every delivery path:

1. wheel install            -- built directly from the source tree;
2. sdist                    -- archive contains the schemas, fixtures stay out;
3. sdist install            -- pip builds a wheel from the sdist and installs it;
4. source-ZIP install       -- the tracked tree is zipped, extracted, and pip
                               installs it, mirroring a GitHub source archive.

For each installed state the child interpreter (a clean venv, ``PYTHONPATH``
removed) asserts that ``provenlattice`` resolved from the venv, that all three
schemas are readable via ``importlib.resources.files(...)``, that their bytes
equal the source bytes, that each parses as JSON, that no test fixture is
distributed, and that the previously published semantics TOMLs and Java
semantic driver source are still present.

Failure means the published contract resources are incomplete or drifted; the
script exits non-zero with the failing layer and reason.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import venv
import zipfile
from pathlib import Path, PurePosixPath

# The three public contract documents named by the Issue.  Kept explicit (no
# glob) so a future stray JSON cannot silently become "published".
SCHEMAS = (
    "factbundle_v2_1.schema.json",
    "evidence_ir_v1.schema.json",
    "evidence_ir_v2.schema.json",
)

# Resources that were already published before #228 and must not regress.
SEMANTICS = (
    "contracts.toml",
    "defect_patterns.toml",
    "locks.toml",
    "taint.toml",
    "vocabularies/cpp.toml",
)
JAVA_DRIVER = "P2bDriver.java"

EVIDENCE_REL = "src/provenlattice/evidence_projection"
SEMANTICS_REL = "src/provenlattice/semantics"
JAVA_REL = "src/provenlattice/java_semantic_driver"

CHILD_SCRIPT = r"""
import hashlib
import importlib.resources as res
import json
import sys

import provenlattice

schemas = json.loads(sys.argv[1])
semantics = json.loads(sys.argv[2])
out = {
    "module": provenlattice.__file__,
    "schemas": {},
    "fixtures_dir": None,
    "semantics": {},
    "java_driver": None,
}
package = res.files("provenlattice.evidence_projection")
schema_dir = package.joinpath("schema")
for name in schemas:
    raw = schema_dir.joinpath(name).read_bytes()
    # Requirement: an installed schema must still be parseable JSON.
    json.loads(raw.decode("utf-8"))
    out["schemas"][name] = hashlib.sha256(raw).hexdigest()
out["fixtures_dir"] = package.joinpath("fixtures").is_dir()

sem = res.files("provenlattice.semantics")
for relative in semantics:
    out["semantics"][relative] = hashlib.sha256(
        sem.joinpath(relative).read_bytes()
    ).hexdigest()
out["java_driver"] = hashlib.sha256(
    res.files("provenlattice.java_semantic_driver")
    .joinpath("P2bDriver.java")
    .read_bytes()
).hexdigest()
sys.stdout.write(json.dumps(out))
"""


class Failure(RuntimeError):
    """A resource-delivery contract violation."""


def check(condition: bool, message: str) -> None:
    if not condition:
        raise Failure(message)


def sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def sanitized_env(overrides: dict | None = None) -> dict:
    """Return the environment without Python path overrides.

    The CI suite exports ``PYTHONPATH=src``; inheriting it would let pip see
    ``src/provenlattice.egg-info`` and skip installing the wheel as "already
    satisfied", which would invalidate every installed-state assertion.
    """
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    if overrides:
        env.update(overrides)
    return env


def run(
    command: list[str], cwd: Path | None = None, env: dict | None = None
) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        command, cwd=cwd, env=env if env is not None else sanitized_env(),
        capture_output=True, text=True,
        encoding="utf-8", errors="replace",
    )
    if proc.returncode != 0:
        raise Failure(
            "command failed: " + " ".join(command) + "\n"
            + "--- stdout tail ---\n" + proc.stdout[-3000:] + "\n"
            + "--- stderr tail ---\n" + proc.stderr[-3000:]
        )
    return proc


def require_build_frontend() -> None:
    import importlib.util

    spec = importlib.util.find_spec("build")
    check(
        spec is not None and spec.origin is not None,
        "the 'build' frontend is missing; run 'python -m pip install build' first",
    )


def build_artifact(source: Path, outdir: Path, kind: str) -> Path:
    shutil.rmtree(outdir, ignore_errors=True)
    outdir.mkdir(parents=True, exist_ok=True)
    run(
        [sys.executable, "-m", "build", f"--{kind}", "--outdir", str(outdir), str(source)]
    )
    pattern = "*.whl" if kind == "wheel" else "*.tar.gz"
    artifacts = sorted(outdir.glob(pattern))
    check(
        len(artifacts) == 1,
        f"expected exactly one {kind} in {outdir}, found {[a.name for a in artifacts]}",
    )
    return artifacts[0]


def archive_entries(artifact: Path, kind: str) -> list[str]:
    if kind == "wheel":
        with zipfile.ZipFile(artifact) as archive:
            return archive.namelist()
    with tarfile.open(artifact) as archive:
        return archive.getnames()


def archive_read(artifact: Path, kind: str, member: str) -> bytes:
    if kind == "wheel":
        with zipfile.ZipFile(artifact) as archive:
            return archive.read(member)
    with tarfile.open(artifact) as archive:
        extracted = archive.extractfile(member)
        check(extracted is not None, f"{artifact.name}: unreadable member {member}")
        return extracted.read()


def member_matches(entries: list[str], kind: str, relative: str) -> list[str]:
    """Return archive members that represent ``relative`` (repo-relative)."""
    if kind == "wheel":
        target = relative.replace("src/", "", 1)
        return [entry for entry in entries if entry == target]
    posix = PurePosixPath(relative).as_posix()
    return [entry for entry in entries if PurePosixPath(entry).as_posix().endswith(posix)]


def verify_archive(kind: str, artifact: Path, source: Path, label: str) -> None:
    entries = archive_entries(artifact, kind)
    check(entries, f"{label}: empty archive")

    # 1/6: each public schema is present exactly once and nothing else is
    # silently published under the evidence_projection package.
    schema_members: dict[str, str] = {}
    for name in SCHEMAS:
        matches = member_matches(entries, kind, f"{EVIDENCE_REL}/schema/{name}")
        check(len(matches) == 1, f"{label}: schema {name} members={matches} (expected 1)")
        schema_members[name] = matches[0]
    evidence_json = [
        entry for entry in entries
        if "evidence_projection" in PurePosixPath(entry).parts
        and entry.endswith(".json")
    ]
    check(
        len(evidence_json) == len(SCHEMAS),
        f"{label}: unexpected evidence_projection JSON members: {evidence_json}",
    )

    # 5: test-only fixtures must never be distributed.
    fixtures = [
        entry for entry in entries
        if "fixtures" in PurePosixPath(entry).parts
    ]
    check(fixtures == [], f"{label}: test fixtures distributed: {fixtures}")

    # 6: previously published resources stay intact.
    for relative in [f"{SEMANTICS_REL}/{item}" for item in SEMANTICS]:
        check(
            member_matches(entries, kind, relative),
            f"{label}: previously published resource missing: {relative}",
        )
    check(
        member_matches(entries, kind, f"{JAVA_REL}/{JAVA_DRIVER}"),
        f"{label}: Java semantic driver source missing",
    )

    # 4/3: published bytes equal source bytes and remain valid JSON.
    for name, member in schema_members.items():
        published = archive_read(artifact, kind, member)
        source_bytes = (source / EVIDENCE_REL / "schema" / name).read_bytes()
        check(
            published == source_bytes,
            f"{label}: schema {name} bytes differ from source (sha256 "
            f"{sha256(published)} vs {sha256(source_bytes)})",
        )
        try:
            json.loads(published.decode("utf-8"))
        except ValueError as exc:
            raise Failure(f"{label}: schema {name} is not valid JSON: {exc}") from exc


def venv_python(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def install_into_venv(python: Path, target: Path) -> None:
    # A standard user installation: pip resolves the declared runtime
    # dependencies from the distribution metadata.
    run(
        [
            str(python), "-m", "pip", "install",
            "--disable-pip-version-check", "--no-input", "--quiet",
            str(target),
        ]
    )


def verify_installed(
    python: Path, venv_dir: Path, source: Path, work: Path, label: str
) -> None:
    env = sanitized_env({"PYTHONNOUSERSITE": "1"})
    neutral = work / f"neutral-{label}"
    neutral.mkdir(exist_ok=True)
    proc = run(
        [
            str(python), "-c", CHILD_SCRIPT,
            json.dumps(list(SCHEMAS)), json.dumps(list(SEMANTICS)),
        ],
        cwd=neutral,
        env=env,
    )
    payload = json.loads(proc.stdout)

    module = Path(payload["module"]).resolve()
    venv_root = venv_dir.resolve()
    check(
        module.is_relative_to(venv_root),
        f"{label}: provenlattice resolved from {module}, not the clean venv "
        f"({venv_root}); the install is shadowed",
    )
    check(
        not module.is_relative_to(source.resolve()),
        f"{label}: provenlattice resolved from the source tree",
    )

    for name in SCHEMAS:
        expected = sha256((source / EVIDENCE_REL / "schema" / name).read_bytes())
        check(
            payload["schemas"].get(name) == expected,
            f"{label}: installed schema {name} hash mismatch or unreadable",
        )

    check(
        payload["fixtures_dir"] is False,
        f"{label}: fixtures directory is present in the installed package",
    )

    for relative in SEMANTICS:
        expected = sha256((source / SEMANTICS_REL / relative).read_bytes())
        check(
            payload["semantics"].get(relative) == expected,
            f"{label}: installed semantics resource {relative} missing or changed",
        )
    expected_driver = sha256((source / JAVA_REL / JAVA_DRIVER).read_bytes())
    check(
        payload["java_driver"] == expected_driver,
        f"{label}: installed Java semantic driver source missing or changed",
    )


def install_state(target: Path, source: Path, work: Path, label: str) -> None:
    venv_dir = work / f"venv-{label}"
    builder = venv.EnvBuilder(with_pip=True, clear=True, symlinks=os.name != "nt")
    builder.create(venv_dir)
    python = venv_python(venv_dir)
    install_into_venv(python, target)
    verify_installed(python, venv_dir, source, work, label)


def _tracked_files(source: Path) -> list[str]:
    proc = subprocess.run(
        ["git", "-C", str(source), "ls-files", "-z"],
        capture_output=True,
    )
    if proc.returncode == 0:
        files = [
            item.decode("utf-8") for item in proc.stdout.split(b"\0") if item
        ]
        if files:
            return files
    # Not a git checkout (e.g. exported tree): walk it instead.
    ignored = {
        ".git", "build", "dist", "__pycache__", ".venv", "venv",
        "node_modules", ".mypy_cache", ".pytest_cache",
    }
    files = []
    for root, dirs, names in os.walk(source):
        dirs[:] = [name for name in dirs if name not in ignored
                   and not name.endswith(".egg-info")]
        for name in names:
            files.append(str((Path(root) / name).relative_to(source)))
    return files


def build_source_zip(source: Path, work: Path) -> Path:
    """Zip the source tree (GitHub source-archive equivalent)."""
    zip_path = work / "provenlattice-source.zip"
    files = _tracked_files(source)
    check(files, "no source files found")
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for relative in files:
            full = source / relative
            if full.is_file():
                archive.write(full, relative)
    extracted = work / "source-zip"
    shutil.rmtree(extracted, ignore_errors=True)
    with zipfile.ZipFile(zip_path) as archive:
        archive.extractall(extracted)
    return extracted


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="repository root (default: parent of this script)",
    )
    parser.add_argument(
        "--work",
        type=Path,
        default=None,
        help="scratch directory (used and kept; default: a fresh temp directory)",
    )
    parser.add_argument(
        "--keep", action="store_true",
        help="keep the default temp scratch directory after the run",
    )
    args = parser.parse_args()

    source = args.source.resolve()
    check((source / "pyproject.toml").is_file(), f"not a repository root: {source}")
    require_build_frontend()

    work = args.work.resolve() if args.work else Path(
        tempfile.mkdtemp(prefix="pl-package-resources-")
    )
    work.mkdir(parents=True, exist_ok=True)
    print(f"[resources] source : {source}")
    print(f"[resources] scratch: {work}")

    try:
        # 1 + 2: direct wheel and sdist, archive-level assertions.
        wheel = build_artifact(source, work / "dist-wheel", "wheel")
        sdist = build_artifact(source, work / "dist-sdist", "sdist")
        verify_archive("wheel", wheel, source, "wheel-archive")
        verify_archive("sdist", sdist, source, "sdist-archive")
        print(f"[resources] archives OK: {wheel.name}, {sdist.name}")

        # 1: direct wheel install.
        install_state(wheel, source, work, "wheel")
        print("[resources] wheel install OK")

        # 2: install from the sdist (pip builds the sdist->wheel path).
        install_state(sdist, source, work, "sdist")
        print("[resources] sdist -> wheel install OK")

        # 3: source ZIP standard install.
        zip_source = build_source_zip(source, work)
        install_state(zip_source, source, work, "zip")
        print("[resources] source-ZIP install OK")

        print("[resources] PASS: public schemas and existing resources are "
              "complete in wheel, sdist, sdist->wheel and source-ZIP installs")
        return 0
    finally:
        if args.keep or args.work is not None:
            print(f"[resources] kept scratch directory: {work}")
        else:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Failure as exc:
        print(f"[resources] FAIL: {exc}", file=sys.stderr)
        raise SystemExit(1)