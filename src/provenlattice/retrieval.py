"""Task-level hybrid retrieval (PL-01).

Deterministic fusion of a graph side (symbol / definition / raw-reference /
file-path matches over the graph storage) and a text side (local BM25 over
repository source) under the frozen a2-r9 contract:

- RRF k=60, uniform; final candidate cap 15; merge key = normalized file path;
- tie-break: name asc, then path asc;
- ``source`` per candidate is one of ``graph`` / ``text`` / ``graph+text``;
- text matches are delivered as ``text_evidence`` only, never disguised as
  graph facts (``graph_facts`` holds graph-backed facts exclusively);
- plain-text candidates may have no ``symbol_id`` (``None``).

Term extraction is the frozen a2 entry-extract v1.0 rule set (categories
c0 > quote > camel > snake > caps > digit > path > plain; plain terms never
enter graph queries; per-category caps; total term cap 40).  Graph entry
reuses the product's ``definition`` and ``raw-references`` query paths and
DB name discovery over the ``nodes`` table; the enhancement probe budget is
the frozen 80.  No persistence, no external services, no model calls.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .text_index import TextIndex, split_components

# -- frozen a2 entry-extract v1.0 rule set ------------------------------------

QUOTE_RE = re.compile(r'"([^"\n]{2,64})"|\'([^\'\n]{2,64})\'|`([^`\n]{2,64})`')
CAMEL_RE = re.compile(r"\b[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]+)+\b")
LOWERCAMEL_RE = re.compile(r"\w*[a-z0-9]+[A-Z][a-z0-9]*(?:[A-Z][a-z0-9]+)*")
ACRONYM_RE = re.compile(r"(?<![A-Za-z0-9])[A-Z]{2,}[a-z0-9]+(?:[A-Z][a-z0-9]+)*(?![A-Za-z0-9_])")
SNAKE_RE = re.compile(r"\b[a-z0-9]+(?:_[a-z0-9]+)+\b")
CAPS_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Z][A-Z0-9_]{2,}(?![A-Za-z0-9])")
VERSION_RE = re.compile(r"\b\d+(?:\.\d+){1,3}\b")
DIGIT_NAME_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*\d+[A-Za-z0-9_]*\b")
ISSUE_RE = re.compile(r"#\d{2,}")
PATH_RE = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+")
EXT_RE = re.compile(r"\b[A-Za-z0-9_.-]+\.(?:c|h|cc|cpp|cxx|hpp|hh|py|rs|S|mk|cmake|yml|yaml|txt|md)\b")
WORD_RE = re.compile(r"\b[a-z]{4,}\b")

STOPWORDS = frozenset({
    "this", "that", "these", "those", "there", "their", "theirs", "them", "they",
    "with", "from", "when", "then", "than", "where", "which", "while", "what",
    "have", "has", "had", "will", "would", "should", "could", "must", "shall",
    "your", "into", "onto", "over", "under", "about", "after", "before", "during",
    "between", "through", "other", "another", "each", "every", "some", "such",
    "same", "both", "more", "most", "less", "only", "also", "very", "much",
    "many", "few", "any", "all", "can", "cannot", "does", "done", "doing",
    "make", "made", "makes", "using", "used", "user", "uses", "file", "files",
    "line", "lines", "case", "time", "code", "test", "tests", "need", "needs",
    "want", "work", "works", "working", "call", "called", "calls", "change",
    "changes", "add", "adds", "added", "fix", "fixed", "fixes", "set", "sets",
    "get", "gets", "new", "old", "out", "per", "via", "its", "not", "but",
    "and", "for", "are", "was", "were", "been", "being", "function", "functions",
    "value", "values", "able", "give", "gives", "given", "allow", "allows",
    "allowed", "instead", "still", "even", "like", "well", "way", "ways",
    "without", "within", "because", "although", "however", "therefore", "thus",
    "once", "twice", "always", "never", "often", "usually", "sometimes",
})

TERM_CAP_TOTAL = 40
CAPS_LIMIT = {"quote": 8, "camel": 8, "snake": 8, "digit_version": 6,
              "path": 8, "plain": 8}
PLAIN_MIN_LEN = 4

# -- frozen fusion contract -----------------------------------------------------

RRF_K = 60
CANDIDATE_CAP = 15
TEXT_TOP_FILES = 15
TEXT_WINDOW_FILES = 8
TEXT_WINDOWS_PER_FILE = 2
BOTH_ADJACENCY_GAP = 10
DERIVED_QUERY_BUDGET = 80
DB_NAMES_PER_TERM = 8
DB_MATCH_PRIORITY = ("exact_ci", "prefix", "substring", "component")
DB_MIN_LEN = {"prefix": 3, "substring": 4, "component_parts": 2}

# mode set (identifier / path / text), all enabled by default
MODE_IDENTIFIER = "identifier"
MODE_PATH = "path"
MODE_TEXT = "text"
ALL_MODES = (MODE_IDENTIFIER, MODE_PATH, MODE_TEXT)


def _norm(path: str | None) -> str:
    return (path or "").replace("\\", "/")


# -- term extraction (frozen a2 entry-extract v1.0) -----------------------------

def extract_terms(problem_statement: str, c0_ids: list[str] = ()) -> dict:
    """Deterministic term extraction; returns {"terms": [...], "q_components": [...]}."""
    statement = problem_statement or ""
    terms: list[dict] = []
    seen: set[str] = set()

    def add(raw: str, category: str, components: list[str],
            plain: bool = False, plain_extra: bool = False) -> bool:
        lowered = raw.lower()
        if lowered in seen:
            return False
        seen.add(lowered)
        terms.append({"term_id": f"t{len(terms) + 1:03d}", "raw": raw, "lower": lowered,
                      "category": category,
                      "source": "blind_c0" if category == "c0" else "statement_derived",
                      "plain": plain or plain_extra, "plain_extra": plain_extra,
                      "components": components})
        return True

    # c0 layer (blind identifiers, original order, exact priority)
    for raw in c0_ids or []:
        add(raw, "c0", split_components(raw))
    # quote (same-char groups)
    count = 0
    for match in QUOTE_RE.finditer(statement):
        text = next(group for group in match.groups() if group)
        text = text.strip("().,;:[]{}")
        if 2 <= len(text) <= 64 and re.search(r"[A-Za-z0-9_]", text) \
                and add(text, "quote", split_components(text)):
            count += 1
            if count >= CAPS_LIMIT["quote"]:
                break
    # camel (+ lower variant): UpperCamel, lowerCamel, AcronymWord
    count = 0
    for pattern in (CAMEL_RE, LOWERCAMEL_RE, ACRONYM_RE):
        for match in pattern.finditer(statement):
            raw = match.group(0)
            if pattern is LOWERCAMEL_RE:
                raw = re.sub(r"^[^a-z0-9]+", "", raw)
                if not raw:
                    continue
            if raw.lower() in STOPWORDS:
                continue
            if not add(raw, "camel", split_components(raw)):
                continue
            add(raw.lower(), "camel_lower", split_components(raw))
            count += 1
            if count >= CAPS_LIMIT["camel"]:
                break
        if count >= CAPS_LIMIT["camel"]:
            break
    # snake (+ lower variant)
    count = 0
    for match in SNAKE_RE.finditer(statement):
        raw = match.group(0)
        if not add(raw, "snake", split_components(raw)):
            continue
        add(raw.lower(), "snake_lower", split_components(raw))
        count += 1
        if count >= CAPS_LIMIT["snake"]:
            break
    # caps
    count = 0
    for match in CAPS_RE.finditer(statement):
        raw = match.group(0)
        if add(raw, "caps", split_components(raw)):
            count += 1
            if count >= CAPS_LIMIT["snake"]:
                break
    # digit: digit-name combos, versions
    count = 0
    for pattern in (DIGIT_NAME_RE, VERSION_RE):
        for match in pattern.finditer(statement):
            raw = match.group(0)
            if raw.isdigit() and len(raw) < 3:
                continue
            if add(raw, "digit", split_components(raw)):
                count += 1
                if count >= CAPS_LIMIT["digit_version"]:
                    break
        if count >= CAPS_LIMIT["digit_version"]:
            break
    # issue refs (digits, text-only)
    for match in ISSUE_RE.finditer(statement):
        raw = match.group(0)[1:]
        if add(raw, "digit_issue", [], plain_extra=True):
            count += 1
            if count >= CAPS_LIMIT["digit_version"]:
                break
    # path clues
    count = 0
    for pattern in (PATH_RE, EXT_RE):
        for match in pattern.finditer(statement):
            raw = match.group(0)
            if add(raw, "path", split_components(raw)):
                count += 1
                if count >= CAPS_LIMIT["path"]:
                    break
        if count >= CAPS_LIMIT["path"]:
            break
    # plain words (frequency desc, then first appearance; top-k)
    words = [match.group(0) for match in WORD_RE.finditer(statement)
             if match.group(0) not in STOPWORDS]
    frequency: dict[str, int] = {}
    for word in words:
        frequency[word] = frequency.get(word, 0) + 1
    ranked_words = sorted(frequency, key=lambda word: (-frequency[word],
                                                       statement.lower().index(word)))
    count = 0
    for word in ranked_words:
        if add(word, "plain", [word], plain=True):
            count += 1
            if count >= CAPS_LIMIT["plain"]:
                break
    # total cap 40
    if len(terms) > TERM_CAP_TOTAL:
        terms = terms[:TERM_CAP_TOTAL]
    q_components: list[str] = []
    seen_components: set[str] = set()
    for term in terms:
        for component in term["components"]:
            if component not in seen_components:
                seen_components.add(component)
                q_components.append(component)
        if term.get("plain_extra") and term["lower"] not in seen_components:
            seen_components.add(term["lower"])
            q_components.append(term["lower"])
    return {"terms": terms, "q_components": q_components}


# -- candidate model --------------------------------------------------------------

@dataclass
class RetrievalCandidate:
    """Unified candidate: graph facts and text matches share one shape."""

    name: str
    kind: str
    file: str
    start_line: int | None
    end_line: int | None
    symbol_id: str | None
    source: str                      # "graph" | "text" | "graph+text"
    rank: int
    rrf_score: float = 0.0
    entry_source: list[str] = field(default_factory=list)
    text_windows: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"name": self.name, "kind": self.kind, "file": _norm(self.file),
                "start_line": self.start_line, "end_line": self.end_line,
                "symbol_id": self.symbol_id, "source": self.source,
                "rank": self.rank, "rrf_score": round(self.rrf_score, 5),
                "entry_source": sorted(self.entry_source),
                "text_windows": self.text_windows}


# -- graph side (identifier / path modes) ----------------------------------------

def _file_of(engine, node: dict) -> str | None:
    metadata = node.get("metadata") or {}
    if isinstance(metadata, str):
        import json
        try:
            metadata = json.loads(metadata)
        except (TypeError, ValueError):
            metadata = {}
    if isinstance(metadata, dict) and metadata.get("path"):
        return str(metadata["path"])
    file_id = node.get("file_id")
    if file_id:
        row = engine.storage.row("SELECT path FROM files WHERE file_id=?", (file_id,))
        if row:
            return str(row["path"])
    return None


def _node_candidate(engine, node: dict, *, source: str, rank: int,
                    entry_source: list[str]) -> RetrievalCandidate | None:
    path = _file_of(engine, node)
    if not path:
        return None
    return RetrievalCandidate(
        name=str(node.get("name") or node.get("qualified_name") or "?"),
        kind=str(node.get("kind") or "Symbol"), file=_norm(path),
        start_line=node.get("start_line"), end_line=node.get("end_line"),
        symbol_id=str(node["id"]), source=source, rank=rank,
        entry_source=entry_source)


def _graph_candidates(engine, terms: list[dict], identifiers: list[str],
                      budget: int) -> tuple[list[RetrievalCandidate], list[dict], dict, list[dict]]:
    """Graph-side candidate generation (deterministic).

    Probes ``definition`` for c0 identifiers first, then derived non-plain
    terms (direct probe, then DB name discovery over ``nodes``), then weak
    raw-reference matching for remaining terms.  Path terms match against the
    graph ``files`` inventory (graph storage).  Plain terms never probe.
    Returns (candidates, graph_facts, term_hits, ambiguity).
    """
    candidates: list[RetrievalCandidate] = []
    graph_facts: list[dict] = []
    ambiguity: list[dict] = []
    term_hits: dict[str, list[str]] = {term["term_id"]: [] for term in terms}
    used = 0
    by_lower = {term["lower"]: term for term in terms}

    def probe(name: str, *, count: bool = True) -> dict | None:
        nonlocal used
        if count and used >= budget:
            return None
        if count:
            used += 1
        result = engine.get_definition(name)
        return result if result.get("data") else None

    def add_from_definition(result: dict, entry: str, name: str) -> None:
        data = result["data"]
        if not data:
            return
        if result.get("definition_ambiguous"):
            ambiguity.append({
                "name": name, "kind": data.get("kind"),
                "candidates": [
                    {"symbol_id": item["symbol_id"], "kind": item["kind"],
                     "qualified_name": item["qualified_name"]}
                    for item in result.get("definition_candidates") or []],
            })
        candidate = _node_candidate(engine, data, source="graph", rank=0,
                                    entry_source=[entry])
        if candidate is None:
            return
        # Deduplicate by (symbol_id, file): keep the first deterministic hit.
        for existing in candidates:
            if existing.symbol_id == candidate.symbol_id:
                return
        candidates.append(candidate)
        graph_facts.append({
            "symbol_id": candidate.symbol_id, "name": candidate.name,
            "kind": candidate.kind, "file": candidate.file,
            "start_line": candidate.start_line, "end_line": candidate.end_line,
            "evidence_ids": result.get("returned_evidence_ids") or [],
        })

    def discover_names(term: dict) -> list[dict]:
        """DB name discovery over ``nodes`` (frozen match priority)."""
        found: list[dict] = []
        lowered = term["lower"]
        for mode in DB_MATCH_PRIORITY:
            if mode == "exact_ci":
                rows = engine.storage.rows(
                    "SELECT * FROM nodes WHERE lower(name)=? ORDER BY name, id LIMIT ?",
                    (lowered, DB_NAMES_PER_TERM))
                for row in rows:
                    found.append({"name": row["name"], "match_kind": "exact_ci"})
            elif mode == "prefix" and len(lowered) >= DB_MIN_LEN["prefix"]:
                rows = engine.storage.rows(
                    "SELECT * FROM nodes WHERE lower(name) LIKE ? ORDER BY name, id LIMIT ?",
                    (lowered + "%", DB_NAMES_PER_TERM))
                for row in rows:
                    found.append({"name": row["name"], "match_kind": "prefix"})
            elif mode == "substring" and len(lowered) >= DB_MIN_LEN["substring"]:
                rows = engine.storage.rows(
                    "SELECT * FROM nodes WHERE lower(name) LIKE ? ORDER BY name, id LIMIT ?",
                    ("%" + lowered + "%", DB_NAMES_PER_TERM))
                for row in rows:
                    found.append({"name": row["name"], "match_kind": "substring"})
            elif mode == "component":
                for component in term["components"]:
                    if len(component) < DB_MIN_LEN["component_parts"]:
                        continue
                    rows = engine.storage.rows(
                        "SELECT * FROM nodes WHERE lower(name) LIKE ? ORDER BY name, id LIMIT ?",
                        ("%" + component + "%", DB_NAMES_PER_TERM))
                    for row in rows:
                        found.append({"name": row["name"], "match_kind": "component"})
            if len(found) >= DB_NAMES_PER_TERM:
                found = found[:DB_NAMES_PER_TERM]
                break
        return found

    def weak_match(term: dict) -> None:
        """Weak-identifier support via raw-references prefix/substring."""
        lowered = term["lower"]
        mode = None
        if len(lowered) >= DB_MIN_LEN["substring"]:
            mode = "substring"
        elif len(lowered) >= DB_MIN_LEN["prefix"]:
            mode = "prefix"
        if mode is None:
            return
        result = engine.get_raw_references(raw_name=lowered, match=mode, limit=50)
        for row in result.get("data") or []:
            if row.get("status") != "resolved":
                continue
            symbol_ids = row.get("candidate_symbols") or []
            if isinstance(symbol_ids, str):
                import json
                try:
                    symbol_ids = json.loads(symbol_ids)
                except (TypeError, ValueError):
                    symbol_ids = []
            for symbol_id in symbol_ids:
                node_row = engine.storage.row(
                    "SELECT * FROM nodes WHERE id=? LIMIT 1", (symbol_id,))
                if not node_row:
                    continue
                candidate = _node_candidate(engine, node_row, source="graph", rank=0,
                                            entry_source=["weak_raw_reference"])
                if candidate is None:
                    continue
                for existing in candidates:
                    if existing.symbol_id == candidate.symbol_id:
                        break
                else:
                    candidates.append(candidate)

    # Phase 1: c0 identifiers (exact priority, never cut; c0 exempt from the
    # enhancement budget per the frozen R7 contract)
    for identifier in identifiers:
        result = probe(identifier, count=False)
        if result is not None:
            add_from_definition(result, "c0_exact", identifier)
            term = by_lower.get(identifier.lower())
            if term:
                term_hits[term["term_id"]].append(identifier)
    # Phase 2: derived non-plain terms, direct probe then DB discovery
    for term in terms:
        if term["category"] == "c0" or term["plain"]:
            continue
        if used >= budget:
            break
        entry = f"derived_{term['category']}"
        result = probe(term["raw"])
        if result is not None:
            add_from_definition(result, entry, term["raw"])
            term_hits[term["term_id"]].append(term["raw"])
            continue
        for discovered in discover_names(term):
            if used + 2 > budget:
                break
            hit = probe(discovered["name"])
            if hit is not None:
                add_from_definition(hit, f"db_{discovered['match_kind']}",
                                    discovered["name"])
                term_hits[term["term_id"]].append(discovered["name"])
    # Phase 3: weak raw-reference matching (identifier mode)
    for term in terms:
        if term["category"] == "c0" or term["plain"]:
            continue
        weak_match(term)
    return candidates, graph_facts, term_hits, ambiguity


def _path_candidates(engine, terms: list[dict]) -> list[RetrievalCandidate]:
    """File-path matches over the graph ``files`` inventory (path mode)."""
    path_terms = [term for term in terms if term["category"] == "path"]
    if not path_terms:
        return []
    rows = engine.storage.rows("SELECT file_id, path FROM files ORDER BY path")
    all_paths = [_norm(str(row["path"])) for row in rows]
    candidates: list[RetrievalCandidate] = []
    for term in path_terms:
        target = _norm(term["raw"])
        matched: list[str] = []
        if target in all_paths:
            matched.append(target)
        for path in all_paths:
            if path == target:
                continue
            if target in path:
                matched.append(path)
        for path in matched[:5]:
            for existing in candidates:
                if existing.file == path and existing.kind == "File":
                    break
            else:
                candidates.append(RetrievalCandidate(
                    name=Path(path).name, kind="File", file=path,
                    start_line=None, end_line=None, symbol_id=None,
                    source="graph", rank=0, entry_source=["path_term"]))
    return candidates


# -- text side ---------------------------------------------------------------------

def _text_candidates(index: TextIndex, q_terms: list[str]
                     ) -> tuple[list[RetrievalCandidate], list[dict], dict]:
    """BM25 top files as text candidates + 13-line evidence windows."""
    ranked, scores, detail = index.search(q_terms, top_n=TEXT_TOP_FILES)
    candidates: list[RetrievalCandidate] = []
    evidence: list[dict] = []
    windowed = ranked[:TEXT_WINDOW_FILES]
    for rank, path in enumerate(ranked, start=1):
        windows = []
        if path in windowed:
            for window in index.line_windows(path, q_terms)[:TEXT_WINDOWS_PER_FILE]:
                windows.append(dict(window))
        candidates.append(RetrievalCandidate(
            name=Path(path).name, kind="File", file=path,
            start_line=windows[0]["start_line"] if windows else None,
            end_line=windows[0]["end_line"] if windows else None,
            symbol_id=None, source="text", rank=0,
            rrf_score=0.0, entry_source=["bm25"], text_windows=windows))
        if windows:
            evidence.append({
                "file": _norm(path), "rank": rank,
                "bm25_score": round(scores[path], 4),
                "term_contributions": detail.get(path, {}),
                "windows": windows})
    stats = {"index_files": index.n, "dict_terms": len(index.df),
             "postings": sum(index.df.values()), "avgdl": round(index.avgdl, 2),
             "fingerprint": index.fingerprint, "version": index.version}
    return candidates, evidence, stats


# -- fusion ---------------------------------------------------------------------------

def _fuse(graph: list[RetrievalCandidate], text: list[RetrievalCandidate],
          limit: int) -> tuple[list[RetrievalCandidate], dict]:
    """RRF k=60 fusion over graph and text units, merged by normalized path.

    A text unit whose file already carries a graph unit is NOT emitted as a
    separate candidate: it contributes its RRF score and text windows to the
    graph unit (source becomes ``graph+text``).  Deterministic tie-break:
    name asc, then path asc.
    """
    units: list[dict] = []
    graph_files: set[str] = set()
    for rank, candidate in enumerate(graph, start=1):
        file_key = _norm(candidate.file)
        graph_files.add(file_key)
        units.append({"candidate": candidate, "file": file_key, "kind": "graph",
                      "rrf": 1.0 / (RRF_K + rank)})
    text_by_file = {_norm(candidate.file): (rank, candidate)
                    for rank, candidate in enumerate(text, start=1)}
    for rank, candidate in enumerate(text, start=1):
        file_key = _norm(candidate.file)
        if file_key in graph_files:
            continue
        units.append({"candidate": candidate, "file": file_key, "kind": "text",
                      "rrf": 1.0 / (RRF_K + rank)})
    # graph+text merge: add the text contribution to graph units on the same file
    for unit in units:
        if unit["kind"] != "graph":
            continue
        text_rank, text_candidate = text_by_file.get(unit["file"], (None, None))
        if text_rank is not None:
            unit["rrf"] += 1.0 / (RRF_K + text_rank)
            unit["fused"] = text_candidate
    units.sort(key=lambda unit: (-unit["rrf"],
                                 (unit["candidate"].name or ""),
                                 unit["file"]))
    final_units = units[:limit]
    only_graph = sum(1 for unit in final_units if unit["kind"] == "graph"
                     and not unit.get("fused"))
    only_text = sum(1 for unit in final_units if unit["kind"] == "text")
    both = sum(1 for unit in final_units if unit.get("fused"))
    results: list[RetrievalCandidate] = []
    for position, unit in enumerate(final_units, start=1):
        candidate = unit["candidate"]
        candidate.rank = position
        candidate.rrf_score = unit["rrf"]
        if unit["kind"] == "graph" and unit.get("fused"):
            candidate.source = "graph+text"
            fused = unit["fused"]
            candidate.text_windows = fused.text_windows
        elif unit["kind"] == "text":
            candidate.source = "text"
        results.append(candidate)
    stats = {"units_total": len(units), "units_final": len(final_units),
             "only_graph": only_graph, "only_text": only_text, "both": both,
             "lost_after_fusion": len(units) - len(final_units),
             "new_after_fusion": 0, "dedup_pairs": both, "rrf_k": RRF_K}
    return results, stats


# -- public entry ---------------------------------------------------------------------

def hybrid_retrieve(engine, task_text: str, *, identifiers: list[str] = (),
                    modes: tuple[str, ...] = ALL_MODES, limit: int = CANDIDATE_CAP,
                    base_commit: str | None = None, index: TextIndex | None = None
                    ) -> dict:
    """Deterministic task-level hybrid retrieval.

    ``engine`` is a ``GraphQuery`` (or protocol-compatible) instance exposing
    ``storage`` (row/rows), ``get_definition`` and ``get_raw_references``.
    ``index`` optionally carries a reusable ``TextIndex`` for incremental
    reuse; when omitted, a fresh index is built from the graph files inventory.
    """
    if limit < 1:
        raise ValueError("limit must be >= 1")
    terms = extract_terms(task_text, list(identifiers))["terms"]
    q_components = extract_terms(task_text, list(identifiers))["q_components"]
    repository = engine.storage.repository()
    repository_row = dict(repository) if repository else {}
    root_value = str(repository_row.get("root_path") or "")
    root_path = Path(root_value) if root_value else None
    files = [(str(row["path"]), str(row["source_hash"])) for row in engine.storage.rows(
        "SELECT path, source_hash FROM files ORDER BY path")]
    text_queries = 0
    index_stats: dict = {}
    text_candidates: list[RetrievalCandidate] = []
    text_evidence: list[dict] = []
    if MODE_TEXT in modes and root_path is not None and root_path.exists():
        if index is None:
            index = TextIndex()
            index.build(root_path, files)
        elif not index.is_fresh(files):
            index.update(root_path, files)
        if index.n:
            text_candidates, text_evidence, index_stats = _text_candidates(
                index, q_components)
        text_queries = 1
    graph_candidates: list[RetrievalCandidate] = []
    graph_facts: list[dict] = []
    term_hits: dict = {}
    ambiguity: list[dict] = []
    if MODE_IDENTIFIER in modes:
        graph_candidates, graph_facts, term_hits, ambiguity = _graph_candidates(
            engine, terms, list(identifiers), DERIVED_QUERY_BUDGET)
    path_candidates: list[RetrievalCandidate] = []
    if MODE_PATH in modes:
        path_candidates = _path_candidates(engine, terms)
    ordered_graph = [*graph_candidates, *path_candidates]
    candidates, fusion_stats = _fuse(ordered_graph, text_candidates, limit)
    if candidates:
        status = "available"
    elif ambiguity:
        status = "ambiguous"
    else:
        status = "empty"
    return {
        "schema": "pl-01-retrieval-v1", "status": status,
        "task_text": task_text, "base_commit": base_commit or "",
        "identifiers": list(identifiers), "terms": terms,
        "q_components": q_components,
        "candidates": [candidate.to_dict() for candidate in candidates],
        "graph_facts": graph_facts, "text_evidence": text_evidence,
        "ambiguity": ambiguity,
        "term_hits": term_hits,
        "fusion_stats": fusion_stats,
        "index_stats": index_stats,
        "query_counts": {"text_queries": text_queries, "graph_probes": 0},
    }
