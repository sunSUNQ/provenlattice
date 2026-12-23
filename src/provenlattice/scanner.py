from __future__ import annotations

import fnmatch
import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path


IGNORED_DIRS = {
    ".git",
    ".hg",
    ".mypy_cache",
    ".provenlattice",
    ".pytest_cache",
    ".tox",
    ".venv",
    "__pycache__",
    "build",
    ".cache",
    "deps",
    "dist",
    "node_modules",
    "out",
    "target",
    "third_party",
    "third-party",
    "vendor",
    "venv",
}
SUPPORTED_EXTENSIONS = {
    ".py": "python", ".pyi": "python",
    ".h": "cpp", ".hh": "cpp", ".hpp": "cpp", ".hxx": "cpp", ".inc": "cpp",
    ".c": "c", ".cc": "cpp", ".cpp": "cpp", ".cxx": "cpp", ".c++": "cpp",
    ".java": "java",
}

# S2 (#190): test classification is path/name based and auditable. The rule
# that matched is published on File and symbol metadata as `test_pattern`; a
# file that matches none is production. `PL_TEST_GLOBS` lets a repository add
# comma-separated fnmatch patterns without changing the defaults.
TEST_DIR_NAMES = frozenset({"test", "tests", "__tests__", "spec", "specs"})
TEST_FILE_PATTERNS = (
    "test_*.py", "*_test.py", "conftest.py",
    "*Test.java", "*Tests.java", "*IT.java", "*TestCase.java",
    "test_*.c", "test_*.cc", "test_*.cpp", "test_*.cxx", "test_*.c++",
    "*_test.c", "*_test.cc", "*_test.cpp", "*_test.cxx", "*_test.c++",
    "*_tests.c", "*_tests.cc", "*_tests.cpp", "*_tests.cxx",
    "*_test.h", "*_test.hpp", "*_test.hh", "*_test.hxx",
    "*Test.cpp", "*Test.cc", "*_unittest.cpp", "*_unit_test.cpp",
    "*.test.py", "*.spec.py",
)
_MOCK_TOKENS = frozenset({"mock", "mocks", "mocked", "fake", "fakes",
                          "stub", "stubs"})
_SPY_TOKENS = frozenset({"spy", "spies"})
_FIXTURE_TOKENS = frozenset({"fixture", "fixtures"})


@dataclass(frozen=True, slots=True)
class SourceFile:
    path: Path
    relative_path: str
    language: str
    source_hash: str
    is_test: bool = False
    test_pattern: str = ""


def content_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _extra_test_patterns() -> tuple[str, ...]:
    raw = os.environ.get("PL_TEST_GLOBS", "")
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _excluded_test_patterns() -> tuple[str, ...]:
    """fnmatch patterns that opt a path out of test classification (#215).

    The filename rules are repository-wide, so a production file such as
    `src/test_helpers.c` can be classified as test code. `PL_TEST_EXCLUDE`
    (comma-separated) wins over every directory and filename rule.
    """
    raw = os.environ.get("PL_TEST_EXCLUDE", "")
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def classify_test_path(relative_path: str) -> tuple[bool, str]:
    """Whether a repository-relative path names test code, and which rule did.

    Directory rules match whole path segments (`tests/`, `spec/`), filename
    rules use fnmatch patterns. `contest.c`, `latest.c` or a directory named
    `contest/` do not match; the returned pattern is published for audit.
    """
    parts = relative_path.replace("\\", "/").split("/")
    name = parts[-1] if parts else ""
    for pattern in _excluded_test_patterns():
        if (fnmatch.fnmatchcase(name, pattern)
                or fnmatch.fnmatchcase(relative_path, pattern)):
            return False, ""
    for part in parts[:-1]:
        if part.lower() in TEST_DIR_NAMES:
            return True, f"dir:{part.lower()}"
    for pattern in (*TEST_FILE_PATTERNS, *_extra_test_patterns()):
        if (fnmatch.fnmatchcase(name, pattern)
                or fnmatch.fnmatchcase(relative_path, pattern)):
            return True, f"glob:{pattern}"
    return False, ""


def _name_tokens(value: str) -> list[str]:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", value or "")
    return [part for part in re.split(r"[^A-Za-z0-9]+", spaced) if part]


def _is_test_symbol_name(name: str, qualified_name: str) -> bool:
    leaf = (name or qualified_name or "").rsplit(".", 1)[-1]
    if leaf.startswith("test_") or leaf.endswith("_test"):
        return True
    if leaf.endswith(("Test", "Tests", "TestCase", "IT")):
        return True
    if leaf.startswith("test") and len(leaf) > 4 and leaf[4].isupper():
        return True
    return False


def classify_test_role(
    name: str, qualified_name: str, kind: str, is_test_file: bool,
) -> tuple[str, str]:
    """A symbol's test role when its file is test code.

    `mock`/`spy`/`fixture` require an exact name token, so `contest` and
    `latest` are not classified by substring. A test-file symbol that matches
    no role stays `unknown` rather than being guessed production or helper.
    """
    if not is_test_file:
        return "production", "file_rule"
    if kind in {"Function", "Method", "Class"} and _is_test_symbol_name(
            name, qualified_name):
        return "test", "name_pattern"
    tokens = {token.lower() for token in _name_tokens(name or qualified_name)}
    if tokens & _MOCK_TOKENS:
        return "mock", "name_token"
    if tokens & _SPY_TOKENS:
        return "spy", "name_token"
    if tokens & _FIXTURE_TOKENS:
        return "fixture", "name_token"
    return "unknown", "unclassified_test_file"


def scan_repository(root: Path) -> list[SourceFile]:
    root = root.resolve()
    files: list[SourceFile] = []
    for path in root.rglob("*"):
        if any(part in IGNORED_DIRS for part in path.relative_to(root).parts[:-1]):
            continue
        if not path.is_file() or path.suffix not in SUPPORTED_EXTENSIONS:
            continue
        relative_path = path.relative_to(root).as_posix()
        is_test, test_pattern = classify_test_path(relative_path)
        data = path.read_bytes()
        files.append(
            SourceFile(
                path=path,
                relative_path=relative_path,
                language=SUPPORTED_EXTENSIONS[path.suffix],
                source_hash=content_hash(data),
                is_test=is_test,
                test_pattern=test_pattern,
            )
        )
    return sorted(files, key=lambda item: item.relative_path)
