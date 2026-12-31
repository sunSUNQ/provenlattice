from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import json
import posixpath
import re

from .identity import edge_id, raw_reference_id
from .models import Edge, Node, ParsedFile, ParsedReference, RawReference

# Bump when reference metadata semantics change: cached rows whose metadata
# lacks the current version are re-resolved so full and incremental index
# runs converge on identical classification.
# 6: S2 #190 — production call sites no longer bind test-code candidates.
# 7: issue #225 — local lambda callable identity: a same-scope direct CALLS
#    now binds the lexically-scoped lambda (local_lambda_resolution) instead
#    of staying unresolved or binding a same-named global.
# 8: issue #227 — C++ lambda lexical scope / call-shape identity isolation.
# 9: #215 — test-only candidates are kept as ambiguous evidence
#    (`test_candidates_only`), never bound; a production file's callers stay
#    visible with include_ambiguous.
# 10: issue-pilot #218 — scope-aware C++ qualified target (`a::run`) /
#     proven receiver type (`a.run` / `a->run`) lookup from the lexical
#     namespace/class prefix, with shadow sentinels for receiver types.
CALL_KIND_VERSION = 10

# Reference syntaxes that can only ever bind to a type-shaped target. Emitted
# by the Java extractor (type usages and `new` constructions); no other
# frontend emits these values, so the guard below is inert for them.
_TYPE_TARGET_SYNTAXES = frozenset({"type_usage", "object_creation"})
# Callable node kinds: a type-target reference must never bind to these
# (P1: a same-file method named like an imported class captured type usages).
_CALLABLE_KINDS = frozenset({"Function", "Method"})
# P2-A R1: instance calls whose receiver shape is a plain identifier (variable,
# field, parameter, lambda parameter or static-imported member constant) have
# no statically known receiver type; the 0.75 unique-name and 0.98 same-file
# heuristic ladders must not produce deterministic bindings for them. The
# resolver demotes those outcomes to ambiguous with candidates preserved.
# Gated on metadata only emitted by the Java extractor (P1 precedent), so
# Python/C/C++ resolution is untouched.
_RECEIVER_UNSAFE_SHAPES = frozenset({"identifier"})

# Shared read-only payloads for the resolver's per-reference outputs.  The
# metadata dict is copy-on-write in ``_guard_call``; candidate lists are never
# mutated after construction (storage only serialises them).
_DEFAULT_REFERENCE_METADATA = {"call_kind_version": CALL_KIND_VERSION}
_LANGUAGE_DEMOTED_REFERENCE_METADATA = {
    **_DEFAULT_REFERENCE_METADATA,
    "demote_reason": "language_incompatible",
}
_EMPTY_CANDIDATES: list[str] = []
# Per-resolve interning caches are bounded so unique payloads cannot retain
# extra key strings or bookkeeping beyond the resolver output.
_METADATA_CACHE_LIMIT = 2048
_CANDIDATE_CACHE_LIMIT = 2048
_SINGLETON_CACHE_LIMIT = 32768


# ---------------------------------------------------------------------------
# C/C++ logical function groups (#189)
#
# A prototype and a definition of one function are two graph nodes: their
# signatures differ whenever the prototype omits a parameter name (`(int)` vs
# `(int x)`). The resolver may therefore leave a call's raw reference
# ambiguous across the declaration and the definition, while `callers` anchors
# on the definition -- the call disappears. These helpers define the safe
# subset that may be treated as one logical target. They deliberately mirror
# the signature/linkage rules the cross-function call analysis already uses,
# but live here so the query layer does not depend on a defect-analysis module.
# ---------------------------------------------------------------------------

_FUNCTION_KINDS = frozenset({"Function", "Method"})
_C_FAMILY_LANGUAGES = frozenset({"c", "cpp"})
_TYPE_WORDS = frozenset({
    "void", "char", "short", "int", "long", "float", "double", "signed",
    "unsigned", "bool", "_Bool", "wchar_t", "char8_t", "char16_t",
    "char32_t", "const", "volatile", "restrict", "__restrict",
    "struct", "class", "union", "enum", "typename", "auto",
})
_TAG_WORDS = frozenset({"struct", "class", "union", "enum"})


def _node_value(node, name: str, default=None):
    if isinstance(node, dict):
        return node.get(name, default)
    return getattr(node, name, default)


def _node_metadata(node) -> dict:
    metadata = _node_value(node, "metadata", {}) or {}
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except (TypeError, ValueError):
            return {}
    return metadata if isinstance(metadata, dict) else {}


def _node_is_definition(node) -> bool:
    return _node_metadata(node).get("definition") is True


def _node_linkage(node) -> str:
    return str(_node_metadata(node).get("linkage") or "")


def _node_language(node) -> str:
    return str(_node_value(node, "language", "") or "")


def _split_top_level(text: str, separator: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    current: list[str] = []
    for char in text:
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth = max(0, depth - 1)
        if char == separator and depth == 0:
            parts.append("".join(current))
            current = []
            continue
        current.append(char)
    parts.append("".join(current))
    return parts


def _parameter_type_key(parameter: str) -> str:
    """A parameter's type spelling, without its name or default value.

    Pointer/reference punctuation is re-spaced before the trailing identifier
    is dropped, so `char* name`, `char *name` and `char *` compare equal
    without guessing at any other punctuation.
    """
    text = " ".join(parameter.split())
    if "=" in text:
        text = text.split("=", 1)[0].rstrip()
    text = " ".join(re.sub(r"\s*([*&]+)\s*", r" \1 ", text).split())
    if not text:
        return ""
    match = re.match(r"^(.*?)([A-Za-z_]\w*)$", text)
    if match is None:
        return text
    prefix, trailing = match.group(1), match.group(2)
    if trailing in _TYPE_WORDS:
        return text
    if not any(re.search(rf"\b{re.escape(word)}\b", prefix) for word in _TYPE_WORDS):
        return text
    words = prefix.strip().split()
    if words and words[-1] in _TAG_WORDS:
        return text
    return prefix.rstrip()


def signature_compatibility_key(signature) -> str:
    """Normalize a function signature for declaration/definition matching.

    Parameter names and default values are dropped; types and the suffix
    (`const`, ref qualifiers) are kept. Template parameter lists and shapes
    the normalizer cannot prove equal are left as raw text, so they only match
    an identical spelling and never merge two overloads by accident.
    """
    if not signature:
        return ""
    text = str(signature).strip()
    open_index = text.find("(")
    if open_index < 0:
        return text
    depth = 0
    close_index = -1
    for index in range(open_index, len(text)):
        char = text[index]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                close_index = index
                break
    if close_index < 0:
        return text
    parameters = text[open_index + 1:close_index]
    suffix = text[close_index + 1:]
    if "<" in parameters or ">" in parameters:
        return text
    parts = _split_top_level(parameters, ",")
    if len(parts) == 1 and parts[0].strip() == "void":
        parts = []
    normalized = [_parameter_type_key(part) for part in parts if part.strip()]
    return f"({','.join(normalized)}){suffix.strip()}"


def _node_relpath(node) -> str:
    return str(_node_metadata(node).get("relative_path") or "").lower()


def _is_header_node(node) -> bool:
    return _node_relpath(node).endswith((".h", ".hh", ".hpp", ".hxx", ".inc"))


def compatible_function_linkage(left, right) -> bool:
    """Whether two C/C++ nodes may name the same linked function.

    Same-file nodes always may (a static prototype and its definition).
    Across files both sides must have external linkage; a missing linkage
    fact or a `static` candidate keeps the group fail-closed. A `.h` file is
    parsed under one frontend, so a C header consumed by a C++ file and a
    declaration consumed by a C file are both language-cpp nodes; a
    cross-language pair is therefore accepted only when one side is a header
    -- two same-named source definitions in different languages are not
    assumed to share a linker symbol.
    """
    left_file = _node_value(left, "file_id")
    right_file = _node_value(right, "file_id")
    if left_file and left_file == right_file:
        return True
    if _node_linkage(left) != "external" or _node_linkage(right) != "external":
        return False
    left_language = _node_language(left)
    right_language = _node_language(right)
    if not left_language or not right_language:
        return False
    if left_language == right_language:
        return True
    if {left_language, right_language} != {"c", "cpp"}:
        return False
    return _is_header_node(left) or _is_header_node(right)


def logical_function_group(anchor, candidates) -> tuple[list, str]:
    """The safe C/C++ declaration/definition group an anchor belongs to.

    Members share kind, qualified name, a compatible signature and a
    compatible linkage; overloads, unrelated same-name functions and
    cross-TU statics are excluded. Returns *(members, limitation)*: the
    limitation is a `;`-joined reason set for excluded candidates (empty when
    the whole candidate set grouped cleanly). A group with more than one
    definition is not safe to merge and falls back to the anchor with a
    `multiple_definitions` limitation -- callers must fail closed instead of
    inventing one target.
    """
    kind = _node_value(anchor, "kind")
    if kind not in _FUNCTION_KINDS:
        return [anchor], "not_function"
    if _node_language(anchor) not in _C_FAMILY_LANGUAGES:
        return [anchor], "not_c_family"
    qualified_name = _node_value(anchor, "qualified_name")
    expected = signature_compatibility_key(_node_value(anchor, "signature"))
    if not expected:
        return [anchor], "signature_unavailable"
    members: dict[str, object] = {}
    limitations: set[str] = set()
    for candidate in (anchor, *candidates):
        candidate_id = _node_value(candidate, "id")
        if not candidate_id or candidate_id in members:
            continue
        if _node_value(candidate, "kind") != kind:
            continue
        if _node_value(candidate, "qualified_name") != qualified_name:
            continue
        if _node_language(candidate) not in _C_FAMILY_LANGUAGES:
            limitations.add("language_incompatible")
            continue
        if signature_compatibility_key(
                _node_value(candidate, "signature")) != expected:
            limitations.add("signature_incompatible")
            continue
        if not compatible_function_linkage(anchor, candidate):
            limitations.add("linkage_incompatible")
            continue
        members[candidate_id] = candidate
    members.setdefault(_node_value(anchor, "id"), anchor)
    if len([member for member in members.values()
            if _node_is_definition(member)]) > 1:
        return [anchor], "multiple_definitions"
    ordered = sorted(members.values(), key=lambda node: str(_node_value(node, "id")))
    return ordered, ";".join(sorted(limitations))


@dataclass(slots=True)
class ResolutionBatch:
    edges: list[Edge]
    references: list[RawReference]
    reprocessed: int
    reused: int


class ReferenceResolver:
    """Resolve parser facts without coupling language grammar logic to graph assembly."""

    def resolve(
        self,
        *,
        parsed_files: dict[str, ParsedFile],
        file_nodes: dict[str, Node],
        symbol_nodes: list[Node],
        generation: int,
        cached_references: dict[str, dict] | None = None,
        changed_file_ids: set[str] | None = None,
        affected_reference_ids: set[str] | None = None,
    ) -> ResolutionBatch:
        edges: list[Edge] = []
        raw_references: list[RawReference] = []
        reprocessed = 0
        reused = 0
        cached_references = cached_references or {}
        changed_file_ids = changed_file_ids or set()
        if affected_reference_ids is None:
            affected_reference_ids = set()
        metadata_cache: dict[str, dict] = {}
        candidate_cache: dict[int, tuple[list[Node], list[str]]] = {}
        singleton_cache: dict[str, list[str]] = {}
        symbols = {node.id: node for node in symbol_nodes}
        by_qualified: dict[str, list[Node]] = defaultdict(list)
        by_name: dict[str, list[Node]] = defaultdict(list)
        by_module = {node.qualified_name: node for node in file_nodes.values()}
        by_file_id: dict[str, list[Node]] = defaultdict(list)
        by_include_suffix: dict[str, list[Node]] = defaultdict(list)
        valid_node_ids = {node.id for node in symbol_nodes}
        valid_node_ids.update(node.id for node in file_nodes.values())
        changed_linkage_names: set[str] = set()
        for node in symbol_nodes:
            # Adding extern "C" need not change the symbol ID. A previously
            # rejected call has no candidate left to invalidate by ID.
            if node.file_id in changed_file_ids and node.metadata.get("c_linkage"):
                changed_linkage_names.add(node.name)
            by_name[node.name].append(node)
            by_qualified[node.qualified_name].append(node)
            if node.file_id:
                by_file_id[node.file_id].append(node)
        for path, node in file_nodes.items():
            parts = path.replace("\\", "/").split("/")
            for index in range(len(parts)):
                by_include_suffix["/".join(parts[index:])].append(node)

        for relative_path, parsed in parsed_files.items():
            file_node = file_nodes[relative_path]
            included = self._direct_includes(relative_path, parsed, file_nodes)
            sources = {node.qualified_name: node for node in by_file_id.get(file_node.id, [])}
            for index, imported in enumerate(parsed.imports):
                source = sources.get(imported.source_qualified_name, file_node)
                module = self._absolute_module(file_node.qualified_name, imported.module)
                cached = self._reuse_record(
                    repo_id=file_node.repo_id, file_node=file_node, source=source,
                    raw_name=imported.target, reference_type="IMPORTS", target_module=module,
                    start_line=imported.metadata.get("start_line"),
                    end_line=imported.metadata.get("end_line"), ordinal=index,
                    generation=generation, cached_references=cached_references,
                    changed_file_ids=changed_file_ids,
                    affected_reference_ids=affected_reference_ids,
                    valid_node_ids=valid_node_ids,
                    metadata_cache=metadata_cache,
                )
                if cached:
                    raw_references.append(cached)
                    reused += 1
                    edge = self._edge_from_record(cached, source, generation)
                    if edge:
                        edges.append(edge)
                    continue
                candidates = [item for item in (by_module.get(module),) if item is not None]
                candidates.extend(by_qualified.get(f"{module}.{imported.target}", []))
                strategy = "import_resolution"
                confidence = 1.0
                if not candidates and imported.metadata.get("syntax") == "preproc_include":
                    include_target = imported.target.replace("\\", "/").lstrip("./")
                    matches = by_include_suffix.get(include_target, [])
                    candidates = matches
                    strategy = "include_resolution"
                    confidence = 1.0 if any(
                        node.metadata.get("relative_path") == include_target for node in matches
                    ) else 0.9
                selected = self._select_candidate(candidates)
                record, was_reused = self._record(
                    repo_id=file_node.repo_id, file_node=file_node, source=source,
                    raw_name=imported.target, reference_type="IMPORTS", target_module=module,
                    start_line=imported.metadata.get("start_line"),
                    end_line=imported.metadata.get("end_line"), ordinal=index,
                    candidates=candidates, strategy=strategy, confidence=confidence,
                    selected=selected,
                    generation=generation, cached_references=cached_references,
                    changed_file_ids=changed_file_ids,
                    affected_reference_ids=affected_reference_ids,
                    valid_node_ids=valid_node_ids,
                    metadata_cache=metadata_cache, candidate_cache=candidate_cache,
                    singleton_cache=singleton_cache,
                )
                raw_references.append(record)
                reused += int(was_reused)
                reprocessed += int(not was_reused)
                edge = self._edge_from_record(record, source, generation)
                if edge:
                    edges.append(edge)
            for index, reference in enumerate(parsed.references):
                # E3-M1-b: when the source lookup misses and we fall back to
                # the File node, record diagnostics on the reference metadata
                # only. This never participates in selection/reuse decisions.
                source = sources.get(reference.source_qualified_name)
                if source is None:
                    source = file_node
                    reference.metadata = {
                        **reference.metadata,
                        "owner_fallback": "file",
                        "intended_source": reference.source_qualified_name,
                    }
                ordinal = index + len(parsed.imports)
                cached = self._reuse_record(
                    repo_id=file_node.repo_id, file_node=file_node, source=source,
                    raw_name=reference.target, reference_type=reference.type,
                    target_module=reference.target_module,
                    start_line=reference.start_line, end_line=reference.end_line,
                    ordinal=ordinal, generation=generation,
                    cached_references=cached_references,
                    changed_file_ids=changed_file_ids,
                    affected_reference_ids=affected_reference_ids,
                    valid_node_ids=valid_node_ids,
                    metadata_cache=metadata_cache,
                )
                if (cached and changed_linkage_names and reference.type == "CALLS"
                        and source.language == "c"
                        and reference.target.rsplit(".", 1)[-1] in changed_linkage_names):
                    affected_reference_ids.add(cached.id)
                    cached = None
                if cached:
                    record, was_reused = cached, True
                else:
                    candidates, selected, strategy, confidence = self._resolve_reference(
                        reference, source, file_node.qualified_name, parsed, by_qualified, by_name
                    )
                    record, was_reused = self._record(
                        repo_id=file_node.repo_id, file_node=file_node, source=source,
                        raw_name=reference.target, reference_type=reference.type,
                        target_module=reference.target_module,
                        start_line=reference.start_line, end_line=reference.end_line,
                        ordinal=ordinal, candidates=candidates,
                        selected=selected, strategy=strategy, confidence=confidence,
                        generation=generation, cached_references=cached_references,
                        changed_file_ids=changed_file_ids,
                        affected_reference_ids=affected_reference_ids,
                        valid_node_ids=valid_node_ids,
                        metadata=reference.metadata,
                        metadata_cache=metadata_cache, candidate_cache=candidate_cache,
                        singleton_cache=singleton_cache,
                    )
                if reference.type == "CALLS" and self._guard_call(
                        record, source, symbols, included, metadata_cache):
                    if was_reused:
                        # A linkage change can keep the same symbol ID. Include
                        # the corrected reference in the incremental write set.
                        affected_reference_ids.add(record.id)
                        was_reused = False
                raw_references.append(record)
                reused += int(was_reused)
                reprocessed += int(not was_reused)
                edge = self._edge_from_record(record, source, generation)
                if edge:
                    edges.append(edge)
        return ResolutionBatch(
            list({edge.id: edge for edge in edges}.values()), raw_references, reprocessed, reused
        )

    @staticmethod
    def _direct_includes(path: str, parsed: ParsedFile, files: dict[str, Node]) -> set[str]:
        """Accept only unambiguous source-relative or repository-root includes."""
        included = set()
        for item in parsed.imports:
            if item.metadata.get("syntax") != "preproc_include":
                continue
            target = item.target.replace("\\", "/")
            paths = {
                posixpath.normpath(target),
                posixpath.normpath(posixpath.join(posixpath.dirname(path), target)),
            }
            matches = [files[p].id for p in paths if p in files]
            if len(matches) == 1:
                included.add(matches[0])
        return included

    def _guard_call(self, record: RawReference, source: Node, symbols: dict[str, Node],
                    included: set[str], metadata_cache: dict[str, dict] | None = None) -> bool:
        """Filter after selection, including cache hits. Never promote a survivor."""
        if not record.candidate_symbols and not record.resolved_symbol_id:
            return False

        def compatible(symbol_id: str) -> bool:
            target = symbols.get(symbol_id)
            if not source.language or not target or not target.language:
                return False
            if source.language == target.language:
                return True
            if target.kind != "Function" or {source.language, target.language} != {"c", "cpp"}:
                return False
            return target.file_id in included or (
                target.metadata.get("c_linkage") is True
                and target.metadata.get("linkage") != "internal"
            )

        rejected = record.resolved_symbol_id is not None and not compatible(record.resolved_symbol_id)
        all_compatible = True
        for sid in record.candidate_symbols:
            if not compatible(sid):
                all_compatible = False
                break
        if not rejected and all_compatible:
            return False
        allowed = [sid for sid in record.candidate_symbols if compatible(sid)]
        record.candidate_symbols = allowed
        if rejected or not record.resolved_symbol_id:
            record.resolved_symbol_id = None
            record.status = "ambiguous" if allowed else "unresolved"
            record.confidence = 0.0
            record.provenance = "tree_sitter_syntax"
            record.resolution_strategy = "language_incompatible_demotion"
            if "demote_reason" not in record.metadata:
                if record.metadata is _DEFAULT_REFERENCE_METADATA:
                    record.metadata = _LANGUAGE_DEMOTED_REFERENCE_METADATA
                else:
                    record.metadata = self._reference_metadata(
                        {**record.metadata, "demote_reason": "language_incompatible"},
                        metadata_cache,
                    )
        return True

    @staticmethod
    def _cached_metadata(cached: dict | None) -> dict:
        if not cached:
            return {}
        try:
            return json.loads(cached.get("metadata") or "{}")
        except (TypeError, ValueError):
            return {}

    def _reuse_record(
        self, *, repo_id: str, file_node: Node, source: Node, raw_name: str,
        reference_type: str, target_module: str | None, start_line: int | None,
        end_line: int | None, ordinal: int, generation: int,
        cached_references: dict[str, dict], changed_file_ids: set[str],
        affected_reference_ids: set[str], valid_node_ids: set[str],
        metadata_cache: dict[str, dict] | None = None,
    ) -> RawReference | None:
        reference_id = raw_reference_id(
            repo_id, file_node.id, source.id, reference_type, raw_name, ordinal
        )
        cached = cached_references.get(reference_id)
        cached_candidate_ids = (
            set(json.loads(cached["candidate_symbols"])) if cached is not None else set()
        )
        if (
            cached is None
            or file_node.id in changed_file_ids
            or reference_id in affected_reference_ids
            or self._cached_metadata(cached).get("call_kind_version") != CALL_KIND_VERSION
            or (
                cached.get("resolved_symbol_id") is not None
                and cached.get("resolved_symbol_id") not in valid_node_ids
            )
            # A raw-reference cache entry is valid only while every candidate
            # it records still exists.  Reusing a partial candidate set after a
            # symbol deletion would preserve stale ambiguous/unresolved facts.
            or not cached_candidate_ids.issubset(valid_node_ids)
        ):
            return None
        return RawReference(
            reference_id, repo_id, file_node.id, source.id, raw_name, reference_type,
            target_module, start_line, end_line, cached["status"],
            json.loads(cached["candidate_symbols"]),
            cached["resolved_symbol_id"], cached["resolution_strategy"],
            cached["provenance"], float(cached["confidence"]), generation,
            self._reference_metadata(json.loads(cached["metadata"]), metadata_cache),
        )

    def _resolve_reference(
        self,
        reference: ParsedReference,
        source: Node,
        source_module: str,
        parsed_file: ParsedFile,
        by_qualified: dict[str, list[Node]],
        by_name: dict[str, list[Node]],
    ) -> tuple[list[Node], Node | None, str, float]:
        if (reference.metadata or {}).get("call_kind") == "indirect":
            # Indirect calls are never name-bound: a member callback, a
            # function-pointer variable or a complex callee expression must
            # not reach a same-named function.
            return [], None, "indirect_call_shape", 0.0
        target = reference.target.strip(".")
        short = target.rsplit(".", 1)[-1]
        wants_type_target = (reference.metadata or {}).get("syntax") in _TYPE_TARGET_SYNTAXES
        receiver_unsafe = (
            reference.type == "CALLS"
            and (reference.metadata or {}).get("receiver_shape") in _RECEIVER_UNSAFE_SHAPES
        )
        if receiver_unsafe:
            metadata = reference.metadata or {}
            metadata.setdefault("demote_reason", "receiver_type_unknown")
        # Local lambda identities (issue #225/#227) are lexically scoped:
        # deterministic binding requires ALL of (unified semantics, no
        # per-case conditions):
        #   - same file (C2): never cross into another translation unit;
        #   - same real enclosing function (C1): local_scope must equal the
        #     call owner's qualified name (with C2, macro test classes that
        #     share a class-level name stay isolated per file);
        #   - bare identifier call only (C3): qualified / member / pointer
        #     calls keep their normal name lookup and never bind a lambda;
        #   - declaration strictly before the call, byte-level (C4):
        #     same-line call-before-declaration stays invisible;
        #   - call inside the lambda's lexical block range (C5): after block
        #     exit the identity is invisible and outer/global lookup resumes.
        # Multiple matches or any missing fact stays conservative (ambiguous
        # with the local candidates only -- never guessed, never a global).
        call_meta = reference.metadata or {}
        test_only: list[Node] = []
        call_byte = call_meta.get("call_byte")
        # Issue-pilot #218: a syntactically qualified callee (`a::run`) or a
        # member call whose receiver type is proven (`a.run` / `a->run` with
        # `a: A`) selects its qualified target before the same-file short-name
        # ladder can merge same-named symbols from other namespaces/classes.
        # The lookup is scope-aware (#218 review): the call's lexical
        # namespace/class prefix is searched from the innermost scope outward,
        # and when several lexical scopes match different symbols the answer
        # stays ambiguous (never an arbitrary target). A target that is
        # missing falls through to the existing fail-closed ladders.
        qualified_target = ""
        if reference.type == "CALLS":
            if call_meta.get("call_shape") == "qualified":
                qualified_target = target
            elif call_meta.get("call_shape") == "member" and call_meta.get("receiver_type"):
                member_name = call_meta.get("member_name") or short
                qualified_target = f"{call_meta['receiver_type']}.{member_name}"
        if qualified_target:
            matched_groups = []
            qualified_hidden: list[Node] = []
            for candidate_target in self._scope_qualified_targets(
                qualified_target, call_meta.get("lexical_scope")
            ):
                visible, hidden = self._split_test_candidates(
                    by_qualified.get(candidate_target, []), source)
                if visible:
                    matched_groups.append(visible)
                if hidden:
                    qualified_hidden.extend(hidden)
            if matched_groups:
                distinct = {
                    node.id: node for group in matched_groups for node in group
                }
                qualified_candidates = list(distinct.values())
                if len(matched_groups) == 1:
                    selected = self._select_candidate(matched_groups[0])
                    return (qualified_candidates, selected,
                            "qualified_name_resolution",
                            0.99 if selected else 0.0)
                # Different lexical scopes name different symbols: keep all
                # of them as ambiguous evidence and never pick one.
                return (qualified_candidates, None,
                        "qualified_name_resolution", 0.0)
            if qualified_hidden:
                # #215: every candidate for the qualified target was test
                # code. Keep them as ambiguous evidence, never bind, and do
                # not fall through to a shorter name ladder.
                hidden_distinct = {
                    node.id: node for node in qualified_hidden
                }
                if not test_only:
                    test_only = list(hidden_distinct.values())
                return test_only, None, "test_candidates_only", 0.0
        local_lambdas = []
        if call_byte is not None and call_meta.get("call_shape") == "identifier":
            local_lambdas = [
                candidate for candidate in by_name.get(short, [])
                if (candidate.metadata or {}).get("local_lambda")
                and candidate.file_id == source.file_id
                and (candidate.metadata or {}).get("local_scope") == source.qualified_name
                and ((candidate.metadata or {}).get("decl_byte") or 0) < call_byte
                and (candidate.metadata or {}).get("scope_start_byte", -1) <= call_byte
                and (candidate.metadata or {}).get("scope_end_byte", call_byte) >= call_byte
            ]
        if local_lambdas:
            if len(local_lambdas) == 1 and not receiver_unsafe:
                return local_lambdas, local_lambdas[0], "local_lambda_resolution", 0.98
            return local_lambdas, None, "local_lambda_resolution", 0.0
        non_local = [
            candidate for candidate in by_name.get(short, [])
            if not (candidate.metadata or {}).get("local_lambda")
        ]
        same_file = [candidate for candidate in non_local if candidate.file_id == source.file_id]
        if wants_type_target:
            # A type usage or `new` construction can only bind to a type node;
            # a same-file member with the same name must not capture it (P1).
            same_file = [c for c in same_file if c.kind not in _CALLABLE_KINDS]
        if len(same_file) == 1 and not receiver_unsafe:
            return same_file, same_file[0], "same_file_resolution", 0.98
        if same_file:
            if receiver_unsafe:
                # P2-A R1: receiver type unknown -> keep candidates, never bind.
                return same_file, None, "same_file_resolution", 0.0
            return same_file, None, "same_file_resolution", 0.0
        if (reference.metadata or {}).get("static_import_collision"):
            # The same-file ladder keeps Java's shadowing rule. Only when no
            # same-file member exists does the collision take over: a bare `m`
            # must not bind a C function named `m`, and only the static imports
            # of this name are candidates.
            collision, collision_hidden = self._split_test_candidates(
                self._static_import_candidates(
                    parsed_file, source_module, target, short, by_qualified),
                source)
            if collision_hidden and not test_only:
                test_only = collision_hidden
            if collision:
                return collision, None, "static_import_collision", 0.0
            if collision_hidden:
                # #215: every collision candidate was test code. Keep them as
                # ambiguous evidence, never bind, and stay inside the collision
                # branch (#136 fail-closed: a collision call must not fall
                # through to an unrelated same-name symbol).
                return collision_hidden, None, "test_candidates_only", 0.0
            # A static-import collision whose imported classes are absent from
            # the graph stays fail-closed here; never fall through to the
            # same-name ladders (review of PR #186).
            return [], None, "static_import_collision", 0.0
        qualified_candidates, qualified_hidden = self._split_test_candidates(
            by_qualified.get(target, []), source)
        if qualified_hidden and not test_only:
            test_only = qualified_hidden
        if qualified_candidates:
            selected = self._select_candidate(qualified_candidates)
            return qualified_candidates, selected, "qualified_name_resolution", 0.99 if selected else 0.0
        if reference.target_module:
            module = self._absolute_module(source_module, reference.target_module)
            qualified = ".".join(part for part in (module, target) if part)
            candidates, import_hidden = self._split_test_candidates(
                by_qualified.get(qualified, []), source)
            if import_hidden and not test_only:
                test_only = import_hidden
            if candidates:
                selected = self._select_candidate(candidates)
                return candidates, selected, "import_resolution", 1.0 if selected else 0.0
        imported_candidates: list[Node] = []
        static_import = bool((reference.metadata or {}).get("static_import"))
        for imported in parsed_file.imports:
            if static_import and not (imported.metadata or {}).get("static"):
                # A bare static-imported call must not pick up an ordinary
                # `import c.m;` class that happens to share the name.
                continue
            local = imported.alias or imported.target
            if local == target or local == short:
                module = self._absolute_module(source_module, imported.module)
                imported_candidates.extend(by_qualified.get(f"{module}.{imported.target}", []))
        imported_candidates, imported_hidden = self._split_test_candidates(
            list({candidate.id: candidate for candidate in imported_candidates}.values()),
            source)
        if imported_hidden and not test_only:
            test_only = imported_hidden
        if len(imported_candidates) == 1:
            return imported_candidates, imported_candidates[0], "unique_imported_symbol_resolution", 0.95
        if len(imported_candidates) > 1:
            return imported_candidates, None, "unique_imported_symbol_resolution", 0.0
        candidates, name_hidden = self._split_test_candidates(non_local, source)
        if name_hidden and not test_only:
            test_only = name_hidden
        if wants_type_target:
            # Mirror the same-file guard for the bare global-name ladder (P1).
            candidates = [c for c in candidates if c.kind not in _CALLABLE_KINDS]
        if candidates and receiver_unsafe:
            # P2-A R1 (global tier): receiver type unknown -> ambiguous.
            return candidates, None, "unique_symbol_resolution", 0.0
        if len(candidates) == 1:
            return candidates, candidates[0], "unique_symbol_resolution", 0.75
        if not candidates and test_only:
            # #215: every candidate was filtered by the test boundary. Keep
            # them as ambiguous evidence -- never bound, no edge -- so a
            # misclassified production file does not lose all of its callers.
            return test_only, None, "test_candidates_only", 0.0
        return candidates, None, "ambiguous" if candidates else "unresolved", 0.0

    def _static_import_candidates(
        self,
        parsed_file: ParsedFile,
        source_module: str,
        target: str,
        short: str,
        by_qualified: dict[str, list[Node]],
    ) -> list[Node]:
        """Only the static imports bound to a colliding bare name."""
        candidates: list[Node] = []
        for imported in parsed_file.imports:
            if not (imported.metadata or {}).get("static"):
                continue
            local = imported.alias or imported.target
            if local != target and local != short:
                continue
            module = self._absolute_module(source_module, imported.module)
            candidates.extend(by_qualified.get(f"{module}.{imported.target}", []))
        return list({candidate.id: candidate for candidate in candidates}.values())

    @staticmethod
    def _visible_candidates(candidates: list[Node], source: Node) -> list[Node]:
        """Candidates a call site may bind, after the S2 test boundary.

        A production source never binds a symbol classified as test code: a
        mock/spy definition that shares a production name must not capture a
        production call. Test sources may still bind production symbols
        (tests legitimately call production). Missing `is_test` metadata is
        the old-index state and stays visible for compatibility; rebuilding
        the graph materializes the marker.
        """
        return ReferenceResolver._split_test_candidates(candidates, source)[0]

    @staticmethod
    def _split_test_candidates(candidates: list[Node],
                               source: Node) -> tuple[list[Node], list[Node]]:
        """*(bindable, test-only)* candidates for a call site.

        A production source never binds a symbol classified as test code (S2).
        The filtered-out candidates are returned separately so a reference
        whose *only* candidates are test code can keep them as ambiguous
        evidence (#215): a zero-candidate `unresolved` row would silently
        drop every caller of a misclassified production file. Test sources
        bind everything, and a missing `is_test` marker is the old-index state.
        """
        if not candidates or (source.metadata or {}).get("is_test"):
            return candidates, []
        visible = [candidate for candidate in candidates
                   if not (candidate.metadata or {}).get("is_test")]
        hidden = [candidate for candidate in candidates
                  if (candidate.metadata or {}).get("is_test")]
        return visible, hidden

    @staticmethod
    def _scope_qualified_targets(text: str, lexical_scope: Any) -> list[str]:
        """Qualified targets from the call's lexical scope outward (#218).

        `a::run` inside `namespace b` tries `b.a.run` before the top-level
        `a.run`; a member call on type `S` inside `namespace n1` tries
        `n1.S.run` before `S.run`. Duplicate keys are removed.
        """
        prefixes: list[str] = []
        if isinstance(lexical_scope, (list, tuple)):
            prefixes = [str(part) for part in lexical_scope if part]
        targets: list[str] = []
        for index in range(len(prefixes), 0, -1):
            targets.append(".".join((*prefixes[:index], text)))
        targets.append(text)
        return list(dict.fromkeys(targets))

    @staticmethod
    def _select_candidate(candidates: list[Node]) -> Node | None:
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]
        unique = list({candidate.id: candidate for candidate in candidates}.values())
        if len(unique) == 1:
            return unique[0]
        signatures = {candidate.signature for candidate in unique}
        definitions = [candidate for candidate in unique if candidate.metadata.get("definition")]
        if len(signatures) == 1 and len(definitions) == 1:
            return definitions[0]
        return None

    @staticmethod
    def _reference_metadata(metadata: dict | None, cache: dict[str, dict] | None) -> dict:
        if not metadata:
            return _DEFAULT_REFERENCE_METADATA
        merged = {"call_kind_version": CALL_KIND_VERSION, **metadata}
        if cache is None:
            return merged
        key = json.dumps(merged, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        cached = cache.get(key)
        if cached is not None:
            return cached
        if len(cache) < _METADATA_CACHE_LIMIT:
            cache[key] = merged
        return merged

    @staticmethod
    def _candidate_ids(candidates: list[Node], source_id: str,
                       cache: dict[int, tuple[list[Node], list[str]]] | None,
                       singleton_cache: dict[str, list[str]] | None = None) -> list[str]:
        if not candidates:
            return _EMPTY_CANDIDATES
        if len(candidates) == 1:
            only = candidates[0].id
            if only == source_id:
                return _EMPTY_CANDIDATES
            if singleton_cache is None:
                return [only]
            shared = singleton_cache.get(only)
            if shared is not None:
                return shared
            shared = [only]
            if len(singleton_cache) < _SINGLETON_CACHE_LIMIT:
                singleton_cache[only] = shared
            return shared
        if cache is None:
            return sorted(node.id for node in candidates if node.id != source_id)
        key = id(candidates)
        entry = cache.get(key)
        if entry is not None and entry[0] is candidates:
            ids = entry[1]
        else:
            ids = sorted(node.id for node in candidates)
            if len(cache) < _CANDIDATE_CACHE_LIMIT:
                cache[key] = (candidates, ids)
        if source_id in ids:
            return [node_id for node_id in ids if node_id != source_id]
        return ids

    def _record(
        self, *, repo_id: str, file_node: Node, source: Node, raw_name: str,
        reference_type: str, target_module: str | None, start_line: int | None,
        end_line: int | None, ordinal: int, candidates: list[Node], strategy: str,
        confidence: float, generation: int, cached_references: dict[str, dict],
        changed_file_ids: set[str], affected_reference_ids: set[str],
        valid_node_ids: set[str],
        selected: Node | None = None,
        metadata: dict | None = None,
        metadata_cache: dict[str, dict] | None = None,
        candidate_cache: dict[int, tuple[list[Node], list[str]]] | None = None,
        singleton_cache: dict[str, list[str]] | None = None,
    ) -> tuple[RawReference, bool]:
        reference_id = raw_reference_id(
            repo_id, file_node.id, source.id, reference_type, raw_name, ordinal
        )
        cached = cached_references.get(reference_id)
        cached_candidate_ids = (
            set(json.loads(cached["candidate_symbols"])) if cached is not None else set()
        )
        can_reuse = (
            cached is not None
            and file_node.id not in changed_file_ids
            and reference_id not in affected_reference_ids
            and self._cached_metadata(cached).get("call_kind_version") == CALL_KIND_VERSION
            and cached_candidate_ids.issubset(valid_node_ids)
            and (
                cached.get("resolved_symbol_id") is None
                or cached.get("resolved_symbol_id") in {node.id for node in candidates}
            )
        )
        if can_reuse:
            candidate_ids = json.loads(cached["candidate_symbols"])
            return RawReference(
                reference_id, repo_id, file_node.id, source.id, raw_name, reference_type,
                target_module, start_line, end_line, cached["status"], candidate_ids,
                cached["resolved_symbol_id"], cached["resolution_strategy"],
                cached["provenance"], float(cached["confidence"]), generation,
                self._reference_metadata(json.loads(cached["metadata"]), metadata_cache),
            ), True
        candidate_ids = self._candidate_ids(candidates, source.id, candidate_cache, singleton_cache)
        if selected is not None and selected.id == source.id:
            selected = None
            candidate_ids = _EMPTY_CANDIDATES
        status = "resolved" if selected else ("ambiguous" if candidate_ids else "unresolved")
        provenance = strategy if status == "resolved" else "tree_sitter_syntax"
        return RawReference(
            reference_id, repo_id, file_node.id, source.id, raw_name, reference_type,
            target_module, start_line, end_line, status, candidate_ids,
            selected.id if selected else None, strategy, provenance,
            confidence if selected else 0.0, generation,
            self._reference_metadata(metadata, metadata_cache),
        ), False

    @staticmethod
    def _absolute_module(source_module: str, module: str) -> str:
        if not module.startswith("."):
            return module
        level = len(module) - len(module.lstrip("."))
        suffix = module[level:]
        package = source_module.split(".")[:-1]
        if level > 1:
            package = package[: -(level - 1)] if level - 1 <= len(package) else []
        return ".".join([*package, *([suffix] if suffix else [])])

    @staticmethod
    def _edge_from_record(
        record: RawReference,
        source: Node,
        generation: int,
    ) -> Edge | None:
        if record.status != "resolved" or not record.resolved_symbol_id:
            return None
        return Edge(
            edge_id(source.id, record.resolved_symbol_id, record.reference_type),
            source.id, record.resolved_symbol_id, record.reference_type,
            provenance=record.provenance, confidence=record.confidence, generation=generation,
            metadata={"raw_reference_id": record.id, "resolution": record.resolution_strategy},
        )
