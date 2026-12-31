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

PL-04 additive contract (compatible with ``pl-01-retrieval-v1``):

- Semantic probes are cached for the lifetime of one request only; the cache
  key distinguishes probe type, normalized + raw name, graph snapshot
  (generation and base_commit) and query parameters (match mode, limit).
  Repeated semantic inputs reuse the cached outcome without calling the
  engine and without consuming the derived probe budget.
- DB name discovery (exact_ci / prefix / substring / component) merges hits
  by normalized name before probing, keeps every matched level and orders
  targets by best level (exact > prefix > substring > component), then by
  normalized name and raw name.  Candidates follow the same match-level
  order (c0 exact first within a level) with stable name/file/line keys.
- ``name_discovery`` is an additive top-level list (always present) recording
  each unique probe target: ``probe_type`` (``definition`` or
  ``raw_reference``), ``name``, ``normalized_name``, ``sources`` (term_id,
  term, origin, match_kinds, raw_match_kinds), aggregated ``match_kinds``,
  ``raw_match_kinds``, ``best_match_kind``, ``probe`` counters
  (executed/cache_hits/budgeted/skipped_by_budget), ``status`` and a bounded
  ``result`` summary.  Existing output fields keep their shape and meaning.
- ``ambiguity`` groups remain keyed by the probed name; their ``candidates``
  list is deterministically capped at ``AMBIGUITY_CANDIDATE_CAP`` (8), with
  additive ``candidate_count``, ``truncated`` and ``cap`` fields.  Retained
  entries keep symbol_id/kind/qualified_name and gain optional file and line
  location when the node row exists.  An ambiguous chosen definition is
  delivered as a candidate but is never emitted as a ``graph_facts`` entry.
- ``query_counts.graph_probes`` reports the actual underlying call count
  (``get_definition`` + ``get_raw_references``, c0 and derived).  Additive
  fields ``graph_probes_definition``, ``graph_probes_raw_reference``,
  ``graph_probe_cache_hits``, ``graph_probe_budget``,
  ``graph_probe_budget_used`` and ``graph_probe_budget_exhausted`` expose
  the breakdown.  ``DERIVED_QUERY_BUDGET`` bounds executed derived probes
  (definition + weak raw-reference); c0 probes stay exempt, cache hits are
  free, and exhaustion stops all further derived probing deterministically.

PL-05 fusion diversity contract (compatible with ``pl-01-retrieval-v1``):

- Fusion keeps RRF k=60, unit-based merging, normalized-file graph+text
  merging and the single ``RetrievalCandidate`` shape.  Graph units are
  deduplicated by exact identity (symbol_id + file/start_line/end_line/kind;
  file/location/name when symbol_id is absent), so distinct symbols with the
  same name or different declaration positions are never merged.  Duplicate
  text files keep the best text rank once.
- A text BM25-hit file gets one deterministic representative: the best
  high-value graph unit on that file when present, otherwise its best
  graph/file unit or text unit.  High-value graph candidates are graph
  definition/declaration symbols (``c0_exact``, ``derived_*``, ``db_*`` or
  explicit definition/declaration/symbol tags; path files and weak raw
  references are excluded).  Protected representatives are selected first,
  bounded by ``limit`` with deterministic RRF-order truncation.
- Per-file quota is ``max(1, ceil(limit / 2))`` while other files still have
  candidate opportunities; protected graph selection visits one high-value
  representative per file before extra same-file symbols, and remaining
  slots are filled in unified RRF order (score desc, name asc, path asc,
  then identity keys).  Quota may relax only when no other file with
  remaining candidates is under quota, so single-file/single-mode results
  are not starved.  No new public JSON fields or fusion_stats keys are
  introduced; ``units_total``/``units_final``/``lost_after_fusion`` continue
  to reflect the deduplicated unit count, selected count and loss.
"""

from __future__ import annotations

import json
import re
import unicodedata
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
MATCH_LEVEL_ORDER = {"exact": 0, "prefix": 1, "substring": 2, "component": 3}
DB_MATCH_TO_LEVEL = {"exact_ci": "exact", "prefix": "prefix",
                     "substring": "substring", "component": "component"}
RAW_MATCH_ORDER = {"exact_ci": 0, "prefix": 1, "substring": 2, "component": 3}
AMBIGUITY_CANDIDATE_CAP = 8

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
    raw_id = node.get("id")
    symbol_id = str(raw_id) if raw_id not in (None, "") else None
    return RetrievalCandidate(
        name=str(node.get("name") or node.get("qualified_name") or "?"),
        kind=str(node.get("kind") or "Symbol"), file=_norm(path),
        start_line=node.get("start_line"), end_line=node.get("end_line"),
        symbol_id=symbol_id, source=source, rank=rank,
        entry_source=entry_source)


def _normalize_name(name: str) -> str:
    return unicodedata.normalize("NFC", str(name or "")).strip()


def _graph_snapshot(engine, base_commit: str | None) -> tuple[str, str]:
    generation = getattr(engine, "graph_generation", None)
    if callable(generation):
        generation = generation()
    return ("" if generation is None else str(generation), str(base_commit or ""))


def _definition_probe_key(name: str, snapshot: tuple[str, str]) -> tuple:
    return ("definition", _normalize_name(name), str(name), snapshot)


def _raw_reference_probe_key(raw_name: str, match: str, limit: int,
                             snapshot: tuple[str, str]) -> tuple:
    return ("raw_reference", str(raw_name), str(match), int(limit), snapshot)


def _candidate_key(candidate: RetrievalCandidate) -> tuple:
    if candidate.symbol_id:
        return ("symbol", candidate.symbol_id)
    return ("location", candidate.name, candidate.kind, candidate.file,
            candidate.start_line, candidate.end_line)


def _unique_definition_items(definitions) -> list[dict]:
    items: list[dict] = []
    seen: set[tuple] = set()
    for item in definitions or []:
        if not isinstance(item, dict):
            continue
        marker = (item.get("symbol_id"), item.get("qualified_name"),
                  item.get("kind"))
        if marker in seen:
            continue
        seen.add(marker)
        items.append({"symbol_id": item.get("symbol_id"),
                      "kind": item.get("kind"),
                      "qualified_name": item.get("qualified_name")})
    items.sort(key=lambda item: (str(item.get("qualified_name") or ""),
                                 str(item.get("symbol_id") or ""),
                                 str(item.get("kind") or "")))
    return items


def _definition_result_summary(engine, result: dict) -> dict:
    data = result.get("data") or {}
    ambiguous = bool(result.get("definition_ambiguous"))
    definition_items = _unique_definition_items(
        result.get("definition_candidates") or [])
    path = _file_of(engine, data) if isinstance(data, dict) else None
    raw_id = data.get("id") if isinstance(data, dict) else None
    return {
        "symbol_id": str(raw_id) if raw_id not in (None, "") else None,
        "qualified_name": data.get("qualified_name") if isinstance(data, dict) else None,
        "kind": data.get("kind") if isinstance(data, dict) else None,
        "file": _norm(path) if path else None,
        "start_line": data.get("start_line") if isinstance(data, dict) else None,
        "end_line": data.get("end_line") if isinstance(data, dict) else None,
        "definition_ambiguous": ambiguous,
        "definition_candidate_count": len(definition_items),
        "definition_candidates_truncated": (
            len(definition_items) > AMBIGUITY_CANDIDATE_CAP),
    }


def _ambiguity_group(engine, name: str, data: dict, definitions, *,
                     match_rank: int) -> dict:
    items = _unique_definition_items(definitions)
    total = len(items)
    retained = items[:AMBIGUITY_CANDIDATE_CAP]
    for item in retained:
        symbol_id = item.get("symbol_id")
        row = engine.storage.row(
            "SELECT * FROM nodes WHERE id=? LIMIT 1", (symbol_id,)) if symbol_id else None
        path = _file_of(engine, row) if row else None
        item["file"] = _norm(path) if path else None
        item["start_line"] = row.get("start_line") if row else None
        item["end_line"] = row.get("end_line") if row else None
    return {
        "name": name,
        "kind": data.get("kind") if isinstance(data, dict) else None,
        "candidates": retained,
        "candidate_count": total,
        "truncated": total > len(retained),
        "cap": AMBIGUITY_CANDIDATE_CAP,
        "_match_rank": match_rank,
        "_normalized_name": _normalize_name(name),
    }


def _parse_candidate_symbols(value) -> list[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return []
    if not isinstance(value, (list, tuple)):
        return []
    result: list[str] = []
    for item in value:
        if isinstance(item, dict):
            item = item.get("symbol_id") or item.get("id")
        if item not in (None, ""):
            result.append(str(item))
    return result


@dataclass
class _ProbeStats:
    budget: int
    definition_calls: int = 0
    raw_reference_calls: int = 0
    cache_hits: int = 0
    budget_used: int = 0
    budget_exhausted: bool = False


_SOURCE_ORIGIN_ORDER = {"c0": 0, "derived_direct": 1, "db_discovered": 2,
                        "weak_raw_reference": 3}


def _source_sort_key(source: dict) -> tuple:
    levels = source.get("match_kinds") or []
    return (MATCH_LEVEL_ORDER.get(levels[0], 99) if levels else 99,
            _SOURCE_ORIGIN_ORDER.get(source.get("origin"), 99),
            str(source.get("term_id") or ""), str(source.get("term") or ""))


class _ProbeSession:
    """Request-scoped semantic probe cache (never shared across requests)."""

    def __init__(self, engine, *, budget: int, snapshot: tuple[str, str]):
        self.engine = engine
        self.snapshot = snapshot
        self.stats = _ProbeStats(budget=budget)
        self._definition_cache: dict[tuple, dict] = {}
        self._raw_cache: dict[tuple, tuple] = {}
        self.targets: dict[str, dict] = {}
        self.raw_records: list[dict] = []

    def budget_available(self) -> bool:
        if self.stats.budget_used >= self.stats.budget:
            self.stats.budget_exhausted = True
            return False
        return True

    @staticmethod
    def _source(term_id: str | None, term: str | None, origin: str,
                match_kinds, raw_match_kinds=()) -> dict:
        levels = sorted({str(item) for item in match_kinds},
                        key=lambda item: MATCH_LEVEL_ORDER.get(item, 99))
        raw_levels = sorted({str(item) for item in raw_match_kinds},
                            key=lambda item: RAW_MATCH_ORDER.get(item, 99))
        return {"term_id": term_id, "term": term, "origin": origin,
                "match_kinds": levels, "raw_match_kinds": raw_levels}

    def probe_definition(self, name: str, *, term_id: str | None,
                         term: str | None, origin: str, match_kinds,
                         raw_match_kinds=(), budgeted: bool) -> dict:
        norm = _normalize_name(name)
        target = self.targets.get(norm)
        if target is None:
            target = {
                "probe_type": "definition", "name": str(name),
                "normalized_name": norm, "sources": [],
                "match_kinds": [], "raw_match_kinds": [],
                "probe": {"executed": False, "cache_hits": 0,
                          "budgeted": bool(budgeted),
                          "skipped_by_budget": False},
                "status": "not_found", "result": None,
                "_raw_result": None, "_source_sigs": set(),
            }
            self.targets[norm] = target
        source = self._source(term_id, term, origin, match_kinds, raw_match_kinds)
        signature = (source["term_id"], source["term"], source["origin"],
                     tuple(source["match_kinds"]),
                     tuple(source["raw_match_kinds"]))
        if signature not in target["_source_sigs"]:
            target["_source_sigs"].add(signature)
            target["sources"].append(source)
        for level in source["match_kinds"]:
            if level not in target["match_kinds"]:
                target["match_kinds"].append(level)
        target["match_kinds"].sort(key=lambda item: MATCH_LEVEL_ORDER.get(item, 99))
        for level in source["raw_match_kinds"]:
            if level not in target["raw_match_kinds"]:
                target["raw_match_kinds"].append(level)
        target["raw_match_kinds"].sort(key=lambda item: RAW_MATCH_ORDER.get(item, 99))
        if target["probe"]["skipped_by_budget"]:
            return target
        if target["probe"]["executed"]:
            self.stats.cache_hits += 1
            target["probe"]["cache_hits"] += 1
            return target
        if budgeted and not self.budget_available():
            target["probe"]["budgeted"] = True
            target["probe"]["skipped_by_budget"] = True
            target["status"] = "skipped_by_budget"
            return target
        key = _definition_probe_key(name, self.snapshot)
        cached = self._definition_cache.get(key)
        if cached is not None:
            self.stats.cache_hits += 1
            target["probe"]["executed"] = True
            target["probe"]["cache_hits"] += 1
            target["_raw_result"] = cached["raw_result"]
            target["result"] = cached["summary"]
            target["status"] = "hit" if cached["raw_result"] is not None else "not_found"
            return target
        result = self.engine.get_definition(name)
        self.stats.definition_calls += 1
        if budgeted:
            self.stats.budget_used += 1
        hit = bool(result and result.get("data"))
        raw_result = result if hit else None
        summary = (_definition_result_summary(self.engine, result)
                   if hit else None)
        self._definition_cache[key] = {"raw_result": raw_result,
                                       "summary": summary}
        target["probe"]["executed"] = True
        target["_raw_result"] = raw_result
        target["result"] = summary
        target["status"] = "hit" if hit else "not_found"
        return target

    def probe_raw_references(self, term: dict, *, match: str, limit: int) -> dict:
        raw_name = term["lower"]
        record = {
            "probe_type": "raw_reference", "name": str(term["raw"]),
            "normalized_name": _normalize_name(term["raw"]),
            "sources": [self._source(term["term_id"], term["raw"],
                                     "weak_raw_reference", (match,))],
            "match_kinds": [match], "raw_match_kinds": [],
            "probe": {"executed": False, "cache_hits": 0, "budgeted": True,
                      "skipped_by_budget": False},
            "status": "not_found", "result": None,
            "_resolved_symbol_ids": [],
        }
        self.raw_records.append(record)
        key = _raw_reference_probe_key(raw_name, match, limit, self.snapshot)
        cached = self._raw_cache.get(key)
        if cached is not None:
            resolved, unresolved, summary, status = cached
            self.stats.cache_hits += 1
            record["probe"]["executed"] = True
            record["probe"]["cache_hits"] = 1
            record["_resolved_symbol_ids"] = list(resolved)
            record["result"] = dict(summary) if summary else None
            record["status"] = status
            return record
        if not self.budget_available():
            record["probe"]["skipped_by_budget"] = True
            record["status"] = "skipped_by_budget"
            return record
        result = self.engine.get_raw_references(
            raw_name=raw_name, match=match, limit=limit)
        self.stats.raw_reference_calls += 1
        self.stats.budget_used += 1
        resolved: list[str] = []
        unresolved = 0
        rows = result.get("data") if isinstance(result, dict) else None
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            if row.get("status") != "resolved":
                unresolved += 1
                continue
            symbol_ids = _parse_candidate_symbols(row.get("candidate_symbols"))
            if not symbol_ids:
                unresolved += 1
                continue
            for symbol_id in symbol_ids:
                if symbol_id not in resolved:
                    resolved.append(symbol_id)
        status = ("hit" if resolved else
                  "unresolved" if unresolved else "not_found")
        summary = ({"symbol_ids": list(resolved),
                    "candidate_count": len(resolved),
                    "unresolved_count": unresolved}
                   if resolved or unresolved else None)
        self._raw_cache[key] = (resolved, unresolved, summary, status)
        record["probe"]["executed"] = True
        record["_resolved_symbol_ids"] = list(resolved)
        record["result"] = dict(summary) if summary else None
        record["status"] = status
        return record


def discover_names(engine, term: dict) -> list[dict]:
    """DB name discovery over ``nodes`` (frozen match priority, PL-04 dedup).

    Rows from exact_ci / prefix / substring / component are merged by
    normalized name before probing; every matched level is retained and
    targets are ordered by best level (exact > prefix > substring >
    component), then normalized name and raw name.  At most
    ``DB_NAMES_PER_TERM`` unique targets are returned.
    """
    lowered = term["lower"]
    found: dict[str, dict] = {}

    def absorb(rows: list[dict], mode: str) -> None:
        level = DB_MATCH_TO_LEVEL[mode]
        for row in rows:
            raw_name = str(row.get("name") or "")
            norm = _normalize_name(raw_name)
            if not norm:
                continue
            entry = found.get(norm)
            if entry is None:
                entry = {"name": raw_name, "normalized_name": norm,
                         "match_kinds": [], "raw_match_kinds": []}
                found[norm] = entry
            elif raw_name < entry["name"]:
                entry["name"] = raw_name
            if level not in entry["match_kinds"]:
                entry["match_kinds"].append(level)
            if mode not in entry["raw_match_kinds"]:
                entry["raw_match_kinds"].append(mode)

    for mode in DB_MATCH_PRIORITY:
        if mode == "exact_ci":
            rows = engine.storage.rows(
                "SELECT * FROM nodes WHERE lower(name)=? ORDER BY name, id LIMIT ?",
                (lowered, DB_NAMES_PER_TERM))
            absorb(rows, mode)
        elif mode == "prefix" and len(lowered) >= DB_MIN_LEN["prefix"]:
            rows = engine.storage.rows(
                "SELECT * FROM nodes WHERE lower(name) LIKE ? ORDER BY name, id LIMIT ?",
                (lowered + "%", DB_NAMES_PER_TERM))
            absorb(rows, mode)
        elif mode == "substring" and len(lowered) >= DB_MIN_LEN["substring"]:
            rows = engine.storage.rows(
                "SELECT * FROM nodes WHERE lower(name) LIKE ? ORDER BY name, id LIMIT ?",
                ("%" + lowered + "%", DB_NAMES_PER_TERM))
            absorb(rows, mode)
        elif mode == "component":
            seen_components: set[str] = set()
            for component in term.get("components") or []:
                if len(component) < DB_MIN_LEN["component_parts"]:
                    continue
                if component in seen_components:
                    continue
                seen_components.add(component)
                rows = engine.storage.rows(
                    "SELECT * FROM nodes WHERE lower(name) LIKE ? ORDER BY name, id LIMIT ?",
                    ("%" + component + "%", DB_NAMES_PER_TERM))
                absorb(rows, mode)
    ordered: list[dict] = []
    for entry in found.values():
        entry["match_kinds"].sort(key=lambda item: MATCH_LEVEL_ORDER[item])
        entry["raw_match_kinds"].sort(key=lambda item: RAW_MATCH_ORDER[item])
        entry["best_match_kind"] = entry["match_kinds"][0]
        entry["match_kind"] = entry["raw_match_kinds"][0]
        ordered.append(entry)
    ordered.sort(key=lambda entry: (MATCH_LEVEL_ORDER[entry["best_match_kind"]],
                                    entry["normalized_name"], entry["name"]))
    return ordered[:DB_NAMES_PER_TERM]


def _finalize_name_discovery(session: _ProbeSession) -> list[dict]:
    records: list[dict] = []
    for target in session.targets.values():
        probe = target["probe"]
        records.append({
            "probe_type": "definition",
            "name": target["name"],
            "normalized_name": target["normalized_name"],
            "sources": sorted(target["sources"], key=_source_sort_key),
            "match_kinds": list(target["match_kinds"]),
            "raw_match_kinds": list(target["raw_match_kinds"]),
            "best_match_kind": (target["match_kinds"][0]
                                if target["match_kinds"] else None),
            "probe": {"executed": bool(probe["executed"]),
                      "cache_hits": int(probe["cache_hits"]),
                      "budgeted": bool(probe["budgeted"]),
                      "skipped_by_budget": bool(probe["skipped_by_budget"])},
            "status": target["status"],
            "result": target["result"],
        })
    for record in session.raw_records:
        probe = record["probe"]
        records.append({
            "probe_type": "raw_reference",
            "name": record["name"],
            "normalized_name": record["normalized_name"],
            "sources": sorted(record["sources"], key=_source_sort_key),
            "match_kinds": list(record["match_kinds"]),
            "raw_match_kinds": list(record["raw_match_kinds"]),
            "best_match_kind": (record["match_kinds"][0]
                                if record["match_kinds"] else None),
            "probe": {"executed": bool(probe["executed"]),
                      "cache_hits": int(probe["cache_hits"]),
                      "budgeted": bool(probe["budgeted"]),
                      "skipped_by_budget": bool(probe["skipped_by_budget"])},
            "status": record["status"],
            "result": record["result"],
        })
    records.sort(key=lambda record: (
        MATCH_LEVEL_ORDER.get(record["best_match_kind"], 99),
        0 if record["probe_type"] == "definition" else 1,
        record["normalized_name"], record["name"], record["probe_type"]))
    return records


def _graph_candidates(engine, terms: list[dict], identifiers: list[str],
                      budget: int, *, snapshot: tuple[str, str] | None = None
                      ) -> tuple[list[RetrievalCandidate], list[dict], dict,
                                 list[dict], list[dict], dict]:
    """Graph-side candidate generation (deterministic).

    Probes ``definition`` for c0 identifiers first (exempt from the derived
    probe budget), then derived non-plain terms (direct probe, then DB name
    discovery over ``nodes``), then weak raw-reference matching.  Semantic
    probes are cached for this request only; DB discovery names are merged by
    normalized name before probing.  Plain terms never probe.
    Returns (candidates, graph_facts, term_hits, ambiguity, name_discovery,
    probe_counts).
    """
    session = _ProbeSession(
        engine, budget=budget,
        snapshot=snapshot if snapshot is not None else _graph_snapshot(engine, None))
    stats = session.stats
    candidate_map: dict[tuple, RetrievalCandidate] = {}
    candidate_meta: dict[tuple, dict] = {}
    fact_map: dict[tuple, dict] = {}
    ambiguous_keys: set[tuple] = set()
    ambiguity_map: dict[str, dict] = {}
    term_hits: dict[str, list[str]] = {term["term_id"]: [] for term in terms}
    term_hit_seen: dict[str, set[str]] = {term["term_id"]: set() for term in terms}
    by_lower = {term["lower"]: term for term in terms}

    def append_term_hit(term_id: str | None, name: str) -> None:
        if term_id is None or term_id not in term_hits:
            return
        if name in term_hit_seen[term_id]:
            return
        term_hit_seen[term_id].add(name)
        term_hits[term_id].append(name)

    def add_from_definition(result: dict, *, entry_tag: str, name: str,
                            term_id: str | None, raw_hit_name: str,
                            match_kind: str, is_c0: bool) -> None:
        data = result.get("data")
        if not data:
            return
        ambiguous = bool(result.get("definition_ambiguous"))
        match_rank = MATCH_LEVEL_ORDER.get(match_kind, 99)
        norm = _normalize_name(name)
        if ambiguous and norm not in ambiguity_map:
            ambiguity_map[norm] = _ambiguity_group(
                engine, name, data, result.get("definition_candidates") or [],
                match_rank=match_rank)
        candidate = _node_candidate(engine, data, source="graph", rank=0,
                                    entry_source=[entry_tag])
        if candidate is None:
            append_term_hit(term_id, raw_hit_name)
            return
        key = _candidate_key(candidate)
        existing = candidate_map.get(key)
        if existing is None:
            candidate_map[key] = candidate
            candidate_meta[key] = {"match_rank": match_rank,
                                   "is_c0": bool(is_c0)}
        else:
            if entry_tag not in existing.entry_source:
                existing.entry_source.append(entry_tag)
            meta = candidate_meta[key]
            meta["match_rank"] = min(meta["match_rank"], match_rank)
            meta["is_c0"] = meta["is_c0"] or bool(is_c0)
            candidate = existing
        if ambiguous:
            ambiguous_keys.add(key)
        # A candidate only becomes a graph fact when its definition is
        # unambiguous and carries a concrete symbol_id.
        if not ambiguous and candidate.symbol_id:
            fact = fact_map.get(key)
            evidence_ids = list(result.get("returned_evidence_ids") or [])
            if fact is None:
                fact_map[key] = {
                    "symbol_id": candidate.symbol_id, "name": candidate.name,
                    "kind": candidate.kind, "file": candidate.file,
                    "start_line": candidate.start_line,
                    "end_line": candidate.end_line,
                    "evidence_ids": evidence_ids,
                }
            else:
                for evidence_id in evidence_ids:
                    if evidence_id not in fact["evidence_ids"]:
                        fact["evidence_ids"].append(evidence_id)
        append_term_hit(term_id, raw_hit_name)

    # Phase 1: c0 identifiers (exact priority, never cut; c0 exempt from the
    # derived probe budget per the frozen R7 contract).
    for identifier in identifiers:
        term = by_lower.get(identifier.lower())
        term_id = term["term_id"] if term else None
        target = session.probe_definition(
            identifier, term_id=term_id, term=identifier, origin="c0",
            match_kinds=("exact",), budgeted=False)
        if target["_raw_result"] is not None:
            add_from_definition(
                target["_raw_result"], entry_tag="c0_exact",
                name=target["name"], term_id=term_id,
                raw_hit_name=identifier, match_kind="exact", is_c0=True)

    derived_terms = [term for term in terms
                     if term["category"] != "c0" and not term["plain"]]

    # Phase 2: derived non-plain terms, direct probe then DB discovery.
    for term in derived_terms:
        if not session.budget_available():
            break
        term_id = term["term_id"]
        target = session.probe_definition(
            term["raw"], term_id=term_id, term=term["raw"],
            origin="derived_direct", match_kinds=("exact",), budgeted=True)
        if target["probe"]["skipped_by_budget"]:
            break
        if target["_raw_result"] is not None:
            add_from_definition(
                target["_raw_result"], entry_tag=f"derived_{term['category']}",
                name=target["name"], term_id=term_id,
                raw_hit_name=term["raw"], match_kind="exact", is_c0=False)
            continue
        for discovered in discover_names(engine, term):
            if not session.budget_available():
                break
            target = session.probe_definition(
                discovered["name"], term_id=term_id, term=term["raw"],
                origin="db_discovered",
                match_kinds=discovered["match_kinds"],
                raw_match_kinds=discovered["raw_match_kinds"],
                budgeted=True)
            if target["probe"]["skipped_by_budget"]:
                break
            if target["_raw_result"] is not None:
                best_raw = discovered["raw_match_kinds"][0]
                add_from_definition(
                    target["_raw_result"],
                    entry_tag=f"db_{best_raw}",
                    name=target["name"], term_id=term_id,
                    raw_hit_name=discovered["name"],
                    match_kind=discovered["best_match_kind"], is_c0=False)
        if stats.budget_exhausted:
            break

    # Phase 3: weak raw-reference matching (identifier mode).
    for term in derived_terms:
        lowered = term["lower"]
        if len(lowered) >= DB_MIN_LEN["substring"]:
            mode = "substring"
        elif len(lowered) >= DB_MIN_LEN["prefix"]:
            mode = "prefix"
        else:
            continue
        if not session.budget_available():
            break
        record = session.probe_raw_references(term, match=mode, limit=50)
        if record["probe"]["skipped_by_budget"]:
            break
        rank = MATCH_LEVEL_ORDER[mode]
        for symbol_id in record["_resolved_symbol_ids"]:
            node_row = engine.storage.row(
                "SELECT * FROM nodes WHERE id=? LIMIT 1", (symbol_id,))
            if not node_row:
                continue
            candidate = _node_candidate(engine, node_row, source="graph", rank=0,
                                        entry_source=["weak_raw_reference"])
            if candidate is None:
                continue
            key = _candidate_key(candidate)
            existing = candidate_map.get(key)
            if existing is None:
                candidate_map[key] = candidate
                candidate_meta[key] = {"match_rank": rank, "is_c0": False}
            else:
                if "weak_raw_reference" not in existing.entry_source:
                    existing.entry_source.append("weak_raw_reference")
                candidate_meta[key]["match_rank"] = min(
                    candidate_meta[key]["match_rank"], rank)

    def candidate_sort_key(key: tuple) -> tuple:
        candidate = candidate_map[key]
        meta = candidate_meta[key]
        return (meta["match_rank"], 0 if meta["is_c0"] else 1,
                candidate.name or "", candidate.file or "",
                candidate.start_line if candidate.start_line is not None else -1,
                candidate.end_line if candidate.end_line is not None else -1,
                candidate.symbol_id or "")

    ordered_keys = sorted(candidate_map, key=candidate_sort_key)
    candidates = [candidate_map[key] for key in ordered_keys]
    graph_facts = [fact_map[key] for key in ordered_keys
                   if key in fact_map and key not in ambiguous_keys]
    ambiguity = [
        {key: value for key, value in group.items() if not key.startswith("_")}
        for group in sorted(
            ambiguity_map.values(),
            key=lambda group: (group["_match_rank"],
                               group["_normalized_name"], group["name"]))
    ]
    name_discovery = _finalize_name_discovery(session)
    probe_counts = {
        "graph_probes": stats.definition_calls + stats.raw_reference_calls,
        "graph_probes_definition": stats.definition_calls,
        "graph_probes_raw_reference": stats.raw_reference_calls,
        "graph_probe_cache_hits": stats.cache_hits,
        "graph_probe_budget": stats.budget,
        "graph_probe_budget_used": stats.budget_used,
        "graph_probe_budget_exhausted": stats.budget_exhausted,
    }
    return (candidates, graph_facts, term_hits, ambiguity,
            name_discovery, probe_counts)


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

def _is_high_value_graph_candidate(candidate: RetrievalCandidate) -> bool:
    """Graph definition/declaration symbol (not path file or weak ref)."""
    if candidate.kind == "File" or not candidate.symbol_id:
        return False
    tags = [str(tag) for tag in (candidate.entry_source or [])]
    if not tags:
        return True
    if any(tag in {"c0_exact", "c0", "definition", "declaration", "symbol"}
           or tag.startswith(("derived_", "db_")) for tag in tags):
        return True
    return not any(tag in {"weak_raw_reference", "path_term", "bm25"}
                   for tag in tags)


def _candidate_identity(candidate: RetrievalCandidate, file_key: str) -> tuple:
    if candidate.symbol_id:
        return ("symbol", candidate.symbol_id, file_key,
                candidate.start_line, candidate.end_line, candidate.kind)
    return ("location", file_key, candidate.start_line, candidate.end_line,
            candidate.kind, candidate.name)


def _unit_sort_key(unit: dict) -> tuple:
    candidate = unit["candidate"]
    return (-unit["rrf"], candidate.name or "", unit["file"],
            candidate.start_line if candidate.start_line is not None else -1,
            candidate.end_line if candidate.end_line is not None else -1,
            candidate.kind or "", candidate.symbol_id or "")


def _select_diverse_units(ordered_units: list[dict], limit: int) -> list[dict]:
    """Bounded representative protection and per-file quota selection."""
    if limit <= 0 or not ordered_units:
        return []
    if len(ordered_units) <= limit:
        return list(ordered_units)
    cap = max(1, (limit + 1) // 2)
    by_file: dict[str, list[dict]] = {}
    for unit in ordered_units:
        by_file.setdefault(unit["file"], []).append(unit)
    text_files = {unit["file"] for unit in ordered_units
                  if unit["kind"] == "text" or unit.get("fused")}
    text_reps: list[dict] = []
    for file_key in text_files:
        file_units = by_file.get(file_key) or []
        graph_units = [unit for unit in file_units if unit["kind"] == "graph"]
        if graph_units:
            high = [unit for unit in graph_units
                    if _is_high_value_graph_candidate(unit["candidate"])]
            text_reps.append(high[0] if high else graph_units[0])
        else:
            text_units = [unit for unit in file_units if unit["kind"] == "text"]
            if text_units:
                text_reps.append(text_units[0])
    text_reps.sort(key=_unit_sort_key)
    high_graph = [unit for unit in ordered_units
                  if unit["kind"] == "graph"
                  and _is_high_value_graph_candidate(unit["candidate"])]
    graph_file_reps: list[dict] = []
    seen_graph_files: set[str] = set()
    for unit in high_graph:
        if unit["file"] not in seen_graph_files:
            seen_graph_files.add(unit["file"])
            graph_file_reps.append(unit)
    if limit == 1:
        protected: list[dict] = []
        seen_markers: set[tuple] = set()
        for unit in [*text_reps, *graph_file_reps, *high_graph]:
            marker = unit["identity"]
            if marker not in seen_markers:
                seen_markers.add(marker)
                protected.append(unit)
        return [min(protected, key=_unit_sort_key)] if protected else [ordered_units[0]]
    selected: list[dict] = []
    selected_ids: set[tuple] = set()
    counts: dict[str, int] = {}

    def add(unit: dict, *, enforce_cap: bool) -> bool:
        marker = unit["identity"]
        if marker in selected_ids:
            return True
        if len(selected) >= limit:
            return False
        file_key = unit["file"]
        if enforce_cap and counts.get(file_key, 0) >= cap:
            return False
        selected.append(unit)
        selected_ids.add(marker)
        counts[file_key] = counts.get(file_key, 0) + 1
        return True

    graph_reserve = (min(len(graph_file_reps), max(1, limit // 2))
                     if graph_file_reps else 0)
    text_budget = limit - graph_reserve if graph_file_reps else limit
    for unit in text_reps[:text_budget]:
        add(unit, enforce_cap=True)
    rep_ids = {unit["identity"] for unit in graph_file_reps}
    protected_graph = [
        *graph_file_reps,
        *[unit for unit in high_graph if unit["identity"] not in rep_ids],
    ]
    for unit in protected_graph:
        if len(selected) >= limit:
            break
        if unit["identity"] in selected_ids:
            continue
        add(unit, enforce_cap=True)
    while len(selected) < limit:
        progressed = False
        for unit in ordered_units:
            if len(selected) >= limit:
                break
            if unit["identity"] in selected_ids:
                continue
            file_key = unit["file"]
            if counts.get(file_key, 0) >= cap:
                has_other_opportunity = any(
                    other["identity"] not in selected_ids
                    and other["identity"] != unit["identity"]
                    and other["file"] != file_key
                    and counts.get(other["file"], 0) < cap
                    for other in ordered_units)
                if has_other_opportunity:
                    continue
            if add(unit, enforce_cap=False):
                progressed = True
        if not progressed:
            break
    return selected


def _fuse(graph: list[RetrievalCandidate], text: list[RetrievalCandidate],
          limit: int) -> tuple[list[RetrievalCandidate], dict]:
    """RRF k=60 fusion with bounded representative protection and diversity.

    Graph and text units are deduplicated by exact identity (symbol_id plus
    declaration location; normalized file/location when symbol_id is absent).
    A text unit whose normalized file already carries graph units contributes
    its RRF score and text windows once to each graph unit on that file and
    is not emitted separately (source becomes ``graph+text``).  Selection is
    deterministic: BM25-hit files get bounded representative protection,
    high-value graph definition/declaration candidates are protected, one
    file cannot fill protected slots while other files retain opportunities,
    and remaining slots are filled in unified RRF order (score desc, name
    asc, path asc, then identity keys).
    """
    units: list[dict] = []
    graph_by_identity: dict[tuple, dict] = {}
    graph_files: set[str] = set()
    for rank, candidate in enumerate(graph, start=1):
        file_key = _norm(candidate.file)
        graph_files.add(file_key)
        identity = _candidate_identity(candidate, file_key)
        existing = graph_by_identity.get(identity)
        if existing is not None:
            merged = list(existing["candidate"].entry_source or [])
            for tag in candidate.entry_source or []:
                if tag not in merged:
                    merged.append(tag)
            existing["candidate"].entry_source = merged
            continue
        unit = {"candidate": candidate, "file": file_key, "kind": "graph",
                "rrf": 1.0 / (RRF_K + rank), "identity": identity}
        graph_by_identity[identity] = unit
        units.append(unit)
    text_by_file: dict[str, tuple[int, RetrievalCandidate]] = {}
    for rank, candidate in enumerate(text, start=1):
        file_key = _norm(candidate.file)
        text_by_file.setdefault(file_key, (rank, candidate))
    seen_text_files: set[str] = set()
    for rank, candidate in enumerate(text, start=1):
        file_key = _norm(candidate.file)
        if file_key in graph_files or file_key in seen_text_files:
            continue
        seen_text_files.add(file_key)
        units.append({"candidate": candidate, "file": file_key, "kind": "text",
                      "rrf": 1.0 / (RRF_K + rank),
                      "identity": ("text", file_key)})
    # graph+text merge: each graph unit on a text-hit file receives the text
    # contribution once; exact duplicate graph identities were merged above.
    for unit in units:
        if unit["kind"] != "graph":
            continue
        text_rank, text_candidate = text_by_file.get(unit["file"], (None, None))
        if text_rank is not None:
            unit["rrf"] += 1.0 / (RRF_K + text_rank)
            unit["fused"] = text_candidate
    ordered_units = sorted(units, key=_unit_sort_key)
    selected = _select_diverse_units(ordered_units, limit)
    final_units = sorted(selected, key=_unit_sort_key)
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
    extracted = extract_terms(task_text, list(identifiers))
    terms = extracted["terms"]
    q_components = extracted["q_components"]
    snapshot = _graph_snapshot(engine, base_commit)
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
    name_discovery: list[dict] = []
    probe_counts: dict = {
        "graph_probes": 0, "graph_probes_definition": 0,
        "graph_probes_raw_reference": 0, "graph_probe_cache_hits": 0,
        "graph_probe_budget": DERIVED_QUERY_BUDGET,
        "graph_probe_budget_used": 0,
        "graph_probe_budget_exhausted": False,
    }
    if MODE_IDENTIFIER in modes:
        (graph_candidates, graph_facts, term_hits, ambiguity,
         name_discovery, probe_counts) = _graph_candidates(
            engine, terms, list(identifiers), DERIVED_QUERY_BUDGET,
            snapshot=snapshot)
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
        "name_discovery": name_discovery,
        "term_hits": term_hits,
        "fusion_stats": fusion_stats,
        "index_stats": index_stats,
        "query_counts": {"text_queries": text_queries, **probe_counts},
    }
