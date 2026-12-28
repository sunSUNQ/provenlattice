"""Deterministic local text index (PL-01).

Derived, non-persisted artifact: built from the graph's ``files`` inventory
(repository source files) and repository source text.  Deterministic under the
frozen a2-r8 contract:

- token pattern ``[A-Za-z_][A-Za-z0-9_.]*|[0-9]+(?:\\.[0-9]+)*`` with component
  splitting on ``_ .`` and camel boundaries (pieces >= 2 chars, lowercased);
- BM25 with k1=1.5, b=0.75 and idf = log(1 + (n - dft + 0.5) / (dft + 0.5));
- 13-line text windows (half width 6) around the top-2 whole/substring line
  hits (whole-token component hit weight 1.0, substring 0.5), merged with
  merge gap 1;
- version fingerprint = sha256(schema version + sorted (path, source_hash)),
  so any file addition / modification / deletion / rename changes the
  fingerprint and invalidates previously reported results.

No persistence, no external services, no model calls.  The index is rebuilt or
updated incrementally by the caller (``GraphQuery.retrieve`` keeps one instance
per session).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from collections import Counter
from pathlib import Path

# Frozen a2-r8 v1.0 constants (see TOKEN-004-A2 config a2.json).
TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*|[0-9]+(?:\.[0-9]+)*")
BM25_K1 = 1.5
BM25_B = 0.75
WINDOW_HALF_WIDTH = 6          # 13-line windows
TOP_LINES = 2                  # strongest hit lines per file
MERGE_GAP = 1                  # window merge gap (lines)
# Independent of PARSER_FACTS_VERSION / CALL_KIND_VERSION: bump only when the
# index schema or scoring contract itself changes.
TEXT_INDEX_SCHEMA_VERSION = 1


def split_components(name: str) -> list[str]:
    """Component split on ``_ .`` and camel boundaries (frozen v1.0 rule).

    ``name`` is a single token; pieces shorter than 2 chars are dropped.
    """
    out: list[str] = []
    for segment in re.split(r"[_.\s]+", name or ""):
        if not segment:
            continue
        index, length = 0, len(segment)
        while index < length:
            end = index + 1
            while end < length and not (segment[end].isupper()
                                        and segment[index:end][-1].islower()):
                end += 1
            piece = segment[index:end]
            if len(piece) >= 2:
                out.append(piece.lower())
            index = end
    return out


def tokenize(text: str) -> list[str]:
    """Deterministic token list for one document (frozen a2-r8 tokenize)."""
    tokens: list[str] = []
    for match in TOKEN_RE.finditer(text or ""):
        tokens.extend(split_components(match.group(0)))
    return tokens


def line_hits(line_text: str, q_terms: list[str]) -> tuple[int, float]:
    """(count, weight): whole-token component hit 1.0, substring 0.5.

    Case-insensitive for the substring path; token membership is
    case-sensitive against the tokenized line (frozen a2-r8 line_hits).
    """
    lowered = (line_text or "").lower()
    tokens = set(tokenize(line_text))
    hits, weight = 0, 0.0
    for term in q_terms:
        if term in tokens:
            hits += 1
            weight += 1.0
        elif term in lowered:
            hits += 1
            weight += 0.5
    return hits, weight


class TextIndex:
    """In-memory BM25 text index over repository files.

    ``files`` entries are ``(path, source_hash)`` pairs as recorded by the
    graph ``files`` table.  Document text is read from ``repo_root / path``.
    """

    def __init__(self) -> None:
        self.repo_root: Path | None = None
        self.docs: dict[str, dict] = {}          # path -> {tokens, freq, length}
        self.df: Counter[str] = Counter()
        self.n = 0
        self.avgdl = 0.0
        self.files: dict[str, str] = {}          # path -> source_hash
        self.fingerprint = ""
        self.stats: dict = {}
        self._build_wall_ms = 0.0

    # -- fingerprint / version -------------------------------------------------

    def _compute_fingerprint(self) -> str:
        payload = {
            "schema_version": TEXT_INDEX_SCHEMA_VERSION,
            "files": sorted(self.files.items()),
        }
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    @property
    def version(self) -> str:
        """Short content-addressed version (changes on any file change)."""
        return self.fingerprint[:16] if self.fingerprint else ""

    # -- build / update --------------------------------------------------------

    def _read_tokens(self, rel_path: str) -> list[str] | None:
        if self.repo_root is None:
            return None
        try:
            text = (self.repo_root / rel_path).read_text(encoding="utf-8", errors="replace")
        except (OSError, UnicodeError):
            return None
        return tokenize(text)

    def _set_doc(self, rel_path: str) -> bool:
        tokens = self._read_tokens(rel_path)
        if tokens is None:
            return False
        self.docs[rel_path] = {"tokens": tokens, "freq": Counter(tokens),
                               "length": len(tokens)}
        return True

    def _recompute(self) -> None:
        self.df = Counter()
        total_length = 0
        for doc in self.docs.values():
            for term in doc["freq"]:
                self.df[term] += 1
            total_length += doc["length"]
        self.n = len(self.docs)
        self.avgdl = total_length / self.n if self.n else 0.0
        self.fingerprint = self._compute_fingerprint()

    def build(self, repo_root: str | Path, files: list[tuple[str, str]]) -> None:
        """Full build from ``(path, source_hash)`` pairs (deterministic)."""
        started = time.perf_counter()
        self.repo_root = Path(repo_root)
        self.docs, self.files = {}, {path: source_hash for path, source_hash in files}
        for rel_path in sorted(self.files):
            self._set_doc(rel_path)
        self._recompute()
        self.stats = {"build_wall_ms": round((time.perf_counter() - started) * 1000, 3)}

    def update(self, repo_root: str | Path, files: list[tuple[str, str]]) -> dict:
        """Incremental update: diff by ``source_hash``, re-index only changes.

        Returns a change ledger: added / modified / removed / unchanged.
        A rename is a remove + add (both recorded).  The fingerprint is
        recomputed, so a stale index can never masquerade as current.
        """
        started = time.perf_counter()
        self.repo_root = Path(repo_root)
        current = {path: source_hash for path, source_hash in files}
        ledger = {"added": [], "modified": [], "removed": [], "unchanged": 0}
        removed = [path for path in self.files if path not in current]
        for path in sorted(removed):
            self.docs.pop(path, None)
            ledger["removed"].append(path)
        for path in sorted(current):
            previous = self.files.get(path)
            if previous is None:
                if self._set_doc(path):
                    ledger["added"].append(path)
            elif previous != current[path]:
                if self._set_doc(path):
                    ledger["modified"].append(path)
            else:
                ledger["unchanged"] += 1
        self.files = current
        self._recompute()
        self.stats = {"update_wall_ms": round((time.perf_counter() - started) * 1000, 3)}
        return ledger

    def is_fresh(self, files: list[tuple[str, str]]) -> bool:
        """True when the given file inventory matches this index's fingerprint."""
        probe = {path: source_hash for path, source_hash in files}
        if probe != self.files:
            return False
        return self._compute_fingerprint() == self.fingerprint

    # -- search ------------------------------------------------------------------

    def search(self, q_terms: list[str], top_n: int | None = None
               ) -> tuple[list[str], dict[str, float], dict[str, dict]]:
        """BM25 ranking (deterministic: score desc, path asc)."""
        idf: dict[str, float] = {}
        for term in set(q_terms):
            df_term = self.df.get(term, 0)
            idf[term] = math.log(1 + (self.n - df_term + 0.5) / (df_term + 0.5))
        scores: dict[str, float] = {}
        detail: dict[str, dict] = {}
        for path, doc in self.docs.items():
            score = 0.0
            per_term: dict[str, float] = {}
            for term in q_terms:
                freq = doc["freq"].get(term, 0)
                if not freq:
                    continue
                tf = (freq * (BM25_K1 + 1)) / (
                    freq + BM25_K1 * (1 - BM25_B + BM25_B * doc["length"] / self.avgdl))
                contribution = idf[term] * tf
                score += contribution
                per_term[term] = round(contribution, 4)
            if score > 0:
                scores[path] = score
                detail[path] = per_term
        ranked = sorted(scores, key=lambda path: (-scores[path], path))
        if top_n is not None:
            ranked = ranked[:top_n]
        return ranked, scores, detail

    def line_windows(self, rel_path: str, q_terms: list[str]) -> list[dict]:
        """13-line windows around the strongest hit lines (deterministic).

        Returns up to ``TOP_LINES`` merged spans of ``{start_line, end_line,
        window_hits, lines}`` (``lines`` = ``[{n, text}]``), best hit first.
        """
        if self.repo_root is None:
            return []
        try:
            lines = (self.repo_root / rel_path).read_text(
                encoding="utf-8", errors="replace").splitlines()
        except (OSError, UnicodeError):
            return []
        scored: list[tuple[float, int]] = []
        for number, line in enumerate(lines, start=1):
            hits, weight = line_hits(line, q_terms)
            if hits:
                scored.append((weight, number))
        scored.sort(key=lambda item: (-item[0], item[1]))
        picked = [number for _, number in scored[:TOP_LINES]]
        spans: list[list[int]] = []
        for number in picked:
            start = max(1, number - WINDOW_HALF_WIDTH)
            end = min(len(lines), number + WINDOW_HALF_WIDTH)
            spans.append([start, end])
        spans.sort()
        merged: list[list[int]] = []
        for start, end in spans:
            if merged and start <= merged[-1][1] + MERGE_GAP:
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([start, end])
        windows: list[dict] = []
        for start, end in merged:
            windows.append({
                "start_line": start,
                "end_line": end,
                "window_hits": [{"line": number, "weight": round(weight, 4)}
                                for weight, number in scored if start <= number <= end][:4],
                "lines": [{"n": number, "text": lines[number - 1]}
                          for number in range(start, end + 1)],
            })
        return windows
