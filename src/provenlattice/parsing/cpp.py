from __future__ import annotations

import re
from bisect import bisect_right
from pathlib import PurePosixPath
from typing import Any

from ..models import ParsedFile, ParsedImport, ParsedReference, ParsedSymbol
from .base import ParseOutcome

try:  # Keep the Python-only installation usable until C grammars are installed.
    import tree_sitter_c
    import tree_sitter_cpp
    from tree_sitter import Language, Parser
except ImportError:  # pragma: no cover - exercised only in incomplete environments.
    tree_sitter_c = tree_sitter_cpp = None
    Language = Parser = None


CPP_EXTENSIONS = frozenset({".h", ".hh", ".hpp", ".hxx", ".inc", ".c", ".cc", ".cpp", ".cxx", ".c++"})

# A1 (issue-pilot #166): frozen giant-ERROR detection threshold for the M2
# preprocessor-stripping fallback. Files whose primary parse contains an ERROR
# node spanning more than this many lines are re-parsed with `#` directive
# lines stripped (all conditional branches kept). Never scattered elsewhere.
A1_FALLBACK_ERROR_THRESHOLD = 10


def _a1_error_span(node: Any) -> int:
    """Max ERROR-node line span in the tree (0 when none)."""
    best = 0
    stack = [node]
    while stack:
        current = stack.pop()
        if current.type == "ERROR":
            span = current.end_point[0] - current.start_point[0]
            if span > best:
                best = span
        for child in current.children:
            stack.append(child)
    return best


def _a1_strip_directives(source: bytes) -> bytes:
    """Blank out preprocessor directive lines, preserving every byte position
    (A1 follow-up #171). Directive content — including backslash-continuation
    lines — becomes spaces of the same byte length, so the stripped text keeps
    the original line numbers and byte coordinates (CRLF and multi-byte UTF-8
    byte lengths preserved)."""
    lines = source.split(b"\n")
    result = bytearray()
    continued = False
    for index, line in enumerate(lines):
        without_cr = line.rstrip(b"\r")
        is_directive = without_cr.lstrip().startswith(b"#")
        if is_directive or continued:
            result.extend(b" " * len(without_cr))
            if line.endswith(b"\r"):
                result.append(0x0D)
            # a continued directive ends at the first line without a trailing
            # backslash (continuation chains terminate there)
            continued = without_cr.endswith(b"\\")
        else:
            result.extend(line)
            continued = False
        if index < len(lines) - 1:
            result.append(0x0A)
    return bytes(result)


def _a1_merge_parsed(primary: ParsedFile, stripped: ParsedFile) -> ParsedFile:
    """A1/M2 additive merge. Primary facts are never overwritten:
    - recovered symbols = stripped Function/Method symbols whose
      (kind, qualified_name, signature) triple is absent from primary;
      branch variants sharing a triple deduplicate via duplicate_sites.
    - recovered references/imports = stripped entries owned by a recovered
      symbol's qualified_name, appended only when the (owner,type,target,
      start_line) tuple is absent from primary.
    """
    primary_triples = {(s.kind, s.qualified_name, s.signature) for s in primary.symbols}
    recovered: list[ParsedSymbol] = []
    recovered_by_triple: dict[tuple[str, str, str], ParsedSymbol] = {}
    for symbol in stripped.symbols:
        if symbol.kind not in ("Function", "Method"):
            continue
        triple = (symbol.kind, symbol.qualified_name, symbol.signature)
        if triple in primary_triples:
            continue
        existing = recovered_by_triple.get(triple)
        if existing is None:
            symbol.metadata["a1_recovered"] = True
            recovered_by_triple[triple] = symbol
            recovered.append(symbol)
        else:
            sites = existing.metadata.setdefault("duplicate_sites", [])
            sites.append({"start_line": symbol.start_line, "end_line": symbol.end_line})
    recovered_names = {s.qualified_name for s in recovered}
    if not recovered_names:
        return primary
    primary_ref_keys = {(r.source_qualified_name, r.type, r.target, r.start_line) for r in primary.references}
    extra_refs = [
        r for r in stripped.references
        if r.source_qualified_name in recovered_names
        and (r.source_qualified_name, r.type, r.target, r.start_line) not in primary_ref_keys
    ]
    primary_import_keys = {(i.source_qualified_name, i.target) for i in primary.imports}
    extra_imports = [
        i for i in stripped.imports
        if i.source_qualified_name in recovered_names
        and (i.source_qualified_name, i.target) not in primary_import_keys
    ]
    return ParsedFile(
        [*primary.symbols, *recovered],
        [*primary.references, *extra_refs],
        [*primary.imports, *extra_imports],
        parser=primary.parser,
    )


def module_name(relative_path: str) -> str:
    return ".".join(PurePosixPath(relative_path).with_suffix("").parts)


class CppExtractor:
    """Normalize the conservative, syntax-only C/C++ Tree-sitter facts."""

    def __init__(self, source: bytes, relative_path: str, language: str = "cpp") -> None:
        self.source = source
        self.line_starts = [0, *(index + 1 for index, value in enumerate(source) if value == 10)]
        self.module = module_name(relative_path)
        self.language = language
        self.scope: list[tuple[str, str]] = []
        self.symbols: list[ParsedSymbol] = []
        self.references: list[ParsedReference] = []
        self.imports: list[ParsedImport] = []
        # Syntax-level callable tracking for call-site classification.
        self.callable_typedefs: set[str] = set()
        self.local_callables: set[str] = set()
        self.function_names: set[str] = set()
        # Issue-pilot #218: lightweight receiver-type environment for member
        # calls (`a.run(1)` with `a: A`). Only simple named parameter/local
        # types are recorded; a missing or non-named type is simply absent,
        # so the resolver stays fail-closed (no receiver_type fact).
        self.type_scopes: list[dict[str, str]] = [{}]

    def text(self, node: Any | None) -> str:
        return "" if node is None else self.source[node.start_byte:node.end_byte].decode("utf-8", "replace")

    def qualified(self, name: str | None = None) -> str:
        return ".".join(part for part in (*(item[0] for item in self.scope), name) if part)

    def owner(self) -> str:
        return self.qualified()

    def line(self, node: Any, *, end: bool = False) -> int:
        return bisect_right(self.line_starts, node.end_byte if end else node.start_byte)

    @staticmethod
    def same_node(left: Any | None, right: Any | None) -> bool:
        return (
            left is not None and right is not None
            and left.type == right.type
            and left.start_byte == right.start_byte
            and left.end_byte == right.end_byte
        )

    def extract(self, root: Any) -> ParsedFile:
        self._walk(root)
        for reference in self.references:
            if reference.type != "CALLS" or reference.metadata.get("call_kind") != "direct":
                continue
            references = [
                name for name in reference.metadata.get("argument_identifiers", [])
                if name in self.function_names
            ]
            if references:
                reference.metadata["function_reference_args"] = references[:4]
        deduplicated: dict[tuple[str, str, str], ParsedSymbol] = {}
        for symbol in self.symbols:
            key = (symbol.kind, symbol.qualified_name, symbol.signature)
            existing = deduplicated.get(key)
            if existing is None:
                deduplicated[key] = symbol
                continue
            declaration_lines = existing.metadata.setdefault("declaration_lines", [])
            declaration_lines.append(existing.start_line)
            if symbol.metadata.get("definition"):
                symbol.metadata["declaration_lines"] = sorted(set(declaration_lines))
                deduplicated[key] = symbol
        return ParsedFile(list(deduplicated.values()), self.references, self.imports, parser="tree-sitter-cpp")

    def _walk(self, node: Any) -> None:
        kind = node.type
        if kind == "preproc_include":
            self._include(node)
            return
        if kind == "namespace_definition":
            self._namespace(node)
            return
        if kind in {"class_specifier", "struct_specifier"}:
            self._class(node)
            return
        if kind in {"function_definition", "declaration", "field_declaration"} and self._function(node):
            return
        if kind in {"type_definition", "alias_declaration", "using_declaration"}:
            self._type(node)
            return
        if kind == "call_expression":
            self._call(node)
            return
        if kind == "lambda_expression":
            # #218: lambda parameters shadow outer receiver types.
            self._walk_lambda(node)
            return
        if kind == "compound_statement":
            # #218: block-local receiver types stay inside their block.
            self.type_scopes.append({})
            for child in node.named_children:
                self._walk(child)
            self.type_scopes.pop()
            return
        if kind == "for_range_loop":
            # #218 review: the range-for variable is scoped to the loop.
            self._walk_for_range(node)
            return
        if kind in {"if_statement", "for_statement", "while_statement",
                    "switch_statement"}:
            # #218 review: init/condition declarations (`if (B *a = ...)`,
            # `for (B *a = ...; ...)`, `while (...)`, `switch (...)`) are in
            # scope for the statement body only; pop them when it ends so a
            # same-named outer receiver is not poisoned afterwards.
            self.type_scopes.append({})
            for child in node.named_children:
                self._walk(child)
            self.type_scopes.pop()
            return
        for child in node.named_children:
            self._walk(child)

    def _namespace(self, node: Any) -> None:
        name = self.text(node.child_by_field_name("name")) or "anonymous"
        qualified = self.qualified(name)
        self.symbols.append(ParsedSymbol("Namespace", name, qualified, self.line(node), self.line(node, end=True),
                                         "namespace", True, {"syntax": "namespace_definition"}))
        self.scope.append((name, "Namespace"))
        body = node.child_by_field_name("body")
        if body:
            for child in body.named_children:
                self._walk(child)
        self.scope.pop()

    def _class(self, node: Any) -> None:
        name = self.text(node.child_by_field_name("name"))
        if not name:
            return
        kind = "Struct" if node.type == "struct_specifier" or any(self.text(child) == "struct" for child in node.children) else "Class"
        bases = self.text(node.child_by_field_name("base_class_clause"))
        self.symbols.append(ParsedSymbol(kind, name, self.qualified(name), self.line(node), self.line(node, end=True),
                                         bases or kind.lower(), True, {"bases": [item.strip() for item in bases.split(",") if item.strip()]}))
        self.scope.append((name, kind))
        body = node.child_by_field_name("body")
        if body:
            for child in body.named_children:
                self._walk(child)
        self.scope.pop()

    def _function(self, node: Any) -> bool:
        declarator = node.child_by_field_name("declarator")
        if declarator is None:
            declarator = next((child for child in node.named_children if "declarator" in child.type), None)
        # The declared NAME lives in the declarator proper. For a variable
        # declaration the "declarator" field is the whole init_declarator
        # (name + initializer); searching that subtree for a function
        # declarator would descend into the initializer (e.g. a lambda body
        # containing a most-vexing-parse declaration) and misclassify the
        # variable as a function (issue #227 / C6). Peel the wrapper first.
        name_declarator = declarator
        if declarator is not None and declarator.type == "init_declarator":
            inner = declarator.child_by_field_name("declarator")
            if inner is not None:
                name_declarator = inner
        name = self._declarator_name(declarator)
        if not name:
            return False
        explicit_scope, short_name = self._split_qualified(name)
        # R1 (issue-pilot #167): variable/field declarations must not produce
        # Function/Method symbols, must not push scope, and their initializer
        # calls stay owned by the enclosing scope (this branch never pops).
        # Function prototypes (declaration nodes with a function_declarator)
        # keep the full symbol path below.
        if node.type in {"declaration", "field_declaration"} and (
            self._find_function_declarator(name_declarator) is None
            or self._is_function_pointer_declarator(name_declarator)
        ):
            if self._is_function_pointer_declarator(name_declarator):
                # A function-pointer variable declaration (`int (*fp)(int);`)
                # declares a callable, not a function.
                self.local_callables.add(short_name)
            inside_function = any(item[1] in {"Function", "Method"} for item in self.scope)
            if inside_function:
                # #218: a local variable's simple named type (`A a;`) is the
                # minimal receiver-type evidence for `a.run()`.
                self._record_local_types(node)
            for child in node.named_children:
                if child.type == "init_declarator":
                    value = child.child_by_field_name("value")
                    if value is not None:
                        if inside_function and value.type == "lambda_expression":
                            # Local lambda (issue #225): a direct lambda
                            # initializer declares a callable identity that is
                            # lexically scoped to the enclosing function. R1
                            # semantics preserved: ordinary variables still
                            # produce no Function/Method symbol.
                            child_name = self._declarator_name(
                                child.child_by_field_name("declarator")) or short_name
                            self._emit_local_lambda(child_name, value)
                        self._walk(value)
            return True
        qualified = ".".join(part for part in (*(item[0] for item in self.scope), *explicit_scope, short_name) if part)
        kind = "Method" if any(item[1] in {"Class", "Struct"} for item in self.scope) or explicit_scope else "Function"
        signature = self._signature(name_declarator, short_name)
        # Linkage is a graph fact the query-time definition follow needs: an
        # external prototype must never be bound to a same-named `static`
        # function in another translation unit (issue-pilot#92 audit). A
        # `static` *member* function keeps external linkage; the keyword there
        # means "no this", not internal linkage.
        internal_linkage = kind == "Function" and any(
            child.type == "storage_class_specifier"
            and self.text(child).strip() == "static"
            for child in node.children
        )
        metadata = {
            "definition": node.type == "function_definition",
            "linkage": "internal" if internal_linkage else "external",
        }
        if self._has_c_linkage(node):
            metadata["c_linkage"] = True
        self.symbols.append(ParsedSymbol(kind, short_name, qualified, self.line(node), self.line(node, end=True),
                                         signature, not short_name.startswith("_"), metadata))
        if kind in {"Function", "Method"}:
            self.function_names.add(short_name)
        if node.type == "function_definition":
            self.local_callables = set()
        elif self._is_function_pointer_declarator(name_declarator):
            # A function-pointer variable declaration (`int (*fp)(int);` or a
            # callback struct field) declares a callable, not a function.
            self.local_callables.add(short_name)
        if node.type == "function_definition":
            self._collect_parameter_callables(name_declarator)
        # E3-M1: push every explicit_scope segment so owner() inside an
        # out-of-line member definition matches the symbol's qualified_name
        # (e.g. `void Foo::bar(){}` body owner == "Foo.bar"). In-line members
        # have an empty explicit_scope, so this degenerates to the old
        # single-element push and stays behavior-identical for them.
        # (Frozen design writes scope.append((*[...], (short_name, kind))),
        # which would nest the tuples into a single scope item; extend with
        # the same element list realizes the design's stated semantics:
        # N+1 flat scope entries, N+1 pops.)
        self.scope.extend((*[(part, kind) for part in explicit_scope], (short_name, kind)))
        # #218: parameter types form the receiver-type environment of the body.
        pushed_types = node.type == "function_definition"
        if pushed_types:
            self.type_scopes.append(self._parameter_types(name_declarator))
        body = node.child_by_field_name("body")
        if body:
            for child in body.named_children:
                self._walk(child)
        if pushed_types:
            self.type_scopes.pop()
        for _ in range(len(explicit_scope) + 1):
            self.scope.pop()
        if node.type in {"declaration", "field_declaration"}:
            # Variable initializers can contain calls (`int x = f();`); walk
            # only the initializer values so they are captured, owned by the
            # enclosing function rather than the declared variable, and
            # without re-emitting type symbols.
            for child in node.named_children:
                if child.type == "init_declarator":
                    value = child.child_by_field_name("value")
                    if value is not None:
                        self._walk(value)
        return True

    def _collect_parameter_callables(self, declarator: Any | None) -> None:
        function = self._find_function_declarator(declarator)
        if function is None:
            return
        parameters = function.child_by_field_name("parameters")
        if parameters is None:
            return
        for parameter in parameters.named_children:
            if parameter.type != "parameter_declaration":
                continue
            param_name = self._declarator_name(parameter.child_by_field_name("declarator"))
            if not param_name:
                continue
            type_node = parameter.child_by_field_name("type")
            type_name = self.text(type_node) if type_node is not None else ""
            if type_name in self.callable_typedefs or self._is_function_pointer_declarator(
                    parameter.child_by_field_name("declarator")):
                self.local_callables.add(param_name)

    def _named_type_name(self, node: Any | None) -> str:
        """Simple named type spelling (`A`, `demo::Service`) or "" (#218).

        Only a direct type identifier or a qualified identifier is accepted;
        template types, `auto`, builtin primitives and computed spellings stay
        unknown so receiver-type evidence never guesses.
        """
        if node is None or node.type not in {"type_identifier", "qualified_identifier"}:
            return ""
        text = self.text(node).strip().replace("::", ".").lstrip(".")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", text):
            return ""
        return text

    def _parameter_list_types(self, parameters: Any | None) -> dict[str, str]:
        """Parameter name -> named type, or "" as an explicit shadow sentinel.

        A parameter whose type is not a simple named type still shadows an
        outer receiver of the same name; recording "" makes ``_receiver_type``
        stop at this scope instead of searching outward (#218 review).
        """
        result: dict[str, str] = {}
        if parameters is None:
            return result
        for parameter in parameters.named_children:
            if parameter.type != "parameter_declaration":
                continue
            name = self._declarator_name(parameter.child_by_field_name("declarator"))
            if not name:
                continue
            type_name = self._named_type_name(parameter.child_by_field_name("type"))
            result[name] = type_name
        return result

    def _parameter_types(self, declarator: Any | None) -> dict[str, str]:
        """Parameter name -> named type, for the receiver-type environment."""
        function = self._find_function_declarator(declarator)
        if function is None:
            return {}
        return self._parameter_list_types(function.child_by_field_name("parameters"))

    def _find_parameter_list(self, node: Any | None) -> Any | None:
        """The parameter_list of a function or lambda declarator (#218)."""
        if node is None:
            return None
        if node.type == "parameter_list":
            return node
        parameters = node.child_by_field_name("parameters")
        if parameters is not None:
            return parameters
        for child in node.named_children:
            if child.type == "parameter_list":
                return child
        return None

    def _walk_lambda(self, node: Any) -> None:
        """Walk a lambda with its parameter types in scope (#218 review)."""
        parameters = None
        for child in node.named_children:
            if child.type in {
                "abstract_function_declarator", "function_declarator",
                "lambda_declarator", "parameter_list",
            }:
                parameters = self._find_parameter_list(child)
                if parameters is not None:
                    break
        self.type_scopes.append(self._parameter_list_types(parameters))
        for child in node.named_children:
            self._walk(child)
        self.type_scopes.pop()

    def _walk_for_range(self, node: Any) -> None:
        """Walk a range-for with its declaration scoped to the loop (#218).

        tree-sitter-cpp gives `for (T &a : range)` the type and declarator
        directly on `for_range_loop` (not a `declaration`), so the loop
        variable is recorded here. A non-named type records the shadow
        sentinel ``""`` so the loop variable never falls through to an outer
        receiver of the same spelling; the scope covers the range expression
        and the body and is popped when the loop ends.
        """
        scope: dict[str, str] = {}
        name = self._declarator_name(node.child_by_field_name("declarator"))
        if name:
            scope[name] = self._named_type_name(node.child_by_field_name("type"))
        self.type_scopes.append(scope)
        for child in node.named_children:
            self._walk(child)
        self.type_scopes.pop()

    def _record_local_types(self, node: Any) -> None:
        """Record local variable types; unknown/auto types shadow with "" (#218).

        Any declaration shadows the same name from an enclosing scope, even
        when its type is `auto`, a template, or unresolved: a sentinel ""
        makes `_receiver_type` stop instead of falling through to an outer
        variable of the same spelling.
        """
        type_name = self._named_type_name(node.child_by_field_name("type"))
        for declarator in node.children_by_field_name("declarator"):
            inner = declarator
            if inner.type == "init_declarator":
                inner = inner.child_by_field_name("declarator") or inner
            name = self._declarator_name(inner)
            if name:
                self.type_scopes[-1][name] = type_name

    def _receiver_type(self, argument: Any | None) -> str:
        """The declared type of a member call's receiver identifier, or ""."""
        if argument is None or argument.type != "identifier":
            return ""
        name = self.text(argument)
        for scope in reversed(self.type_scopes):
            if name in scope:
                # "" is an explicit shadow sentinel: never search outward.
                return scope[name]
        return ""

    def _lexical_scope(self) -> list[str]:
        """Enclosing namespace/class names at the current walk position (#218)."""
        entries = list(self.scope)
        if entries and entries[-1][1] in {"Function", "Method"}:
            entries = entries[:-1]
        return [name for name, _kind in entries]

    def _emit_local_lambda(self, short_name: str, value: Any) -> None:
        """Local lambda callable identity, scoped to the enclosing function.

        Issue #225/#227: a C++ local lambda (`auto name = [...](){...}` directly
        initialized inside a function body) gets a Symbol-kind callable node
        whose qualified name embeds its lexical scope (owner().name). The
        resolver's deterministic binding (issue #227) requires structured
        facts on every identity:

        - ``decl_byte``: the lambda expression's start byte -- the precise
          declaration position (same-line order uses bytes, C4);
        - ``scope_start_byte`` / ``scope_end_byte``: the nearest enclosing
          compound statement's byte range -- the lambda is only visible
          inside its lexical block (C5);
        - signature ``lambda@{start_byte}``: a collision-free per-declaration
          key (two lambdas on one line stay distinct identities, M04).

        The resolver adds the file and enclosing-function constraints (C1/C2)
        and the bare-identifier call-shape gate (C3). ``Symbol`` is an
        existing node kind not included in query SYMBOL_KINDS, so global
        symbol queries stay clean.
        """
        scope = self.owner()
        qualified = f"{scope}.{short_name}" if scope else short_name
        self.local_callables.add(short_name)
        block = self._enclosing_block(value)
        self.symbols.append(ParsedSymbol(
            "Symbol", short_name, qualified,
            self.line(value), self.line(value, end=True),
            signature=f"lambda@{value.start_byte}",
            public=False,
            metadata={
                "syntax": "lambda_expression", "local_lambda": True,
                "local_scope": scope, "definition": True,
                "decl_byte": value.start_byte,
                "scope_start_byte": block.start_byte,
                "scope_end_byte": block.end_byte,
            },
        ))

    @staticmethod
    def _enclosing_block(node: Any) -> Any:
        """The nearest enclosing compound statement, or the node itself.

        A lambda's lexical visibility ends where its block ends (issue #227
        C5); calls after block exit must never bind the identity.
        """
        current = node
        while current is not None and current.type != "compound_statement":
            current = current.parent
        return current if current is not None else node

    def _is_function_pointer_declarator(self, declarator: Any | None) -> bool:
        function = self._find_function_declarator(declarator)
        if function is None:
            return False
        stack = [function.child_by_field_name("declarator")]
        while stack:
            current = stack.pop()
            if current is None:
                continue
            if current.type == "parenthesized_declarator":
                return True
            stack.extend(current.named_children)
        return False

    def _type(self, node: Any) -> None:
        name_node = node.child_by_field_name("name") or node.child_by_field_name("declarator")
        name = self._declarator_name(name_node) or self.text(name_node)
        if not name or "(" in name:
            return
        name = name.split("::")[-1]
        if node.type == "type_definition" and self._is_function_pointer_declarator(
                node.child_by_field_name("declarator")):
            self.callable_typedefs.add(name)
        self.symbols.append(ParsedSymbol("Type", name, self.qualified(name), self.line(node), self.line(node, end=True),
                                         self._normalize(self.text(node)), True, {"syntax": node.type}))

    def _include(self, node: Any) -> None:
        path = self.text(node.child_by_field_name("path")) or self.text(node)
        path = path.removeprefix("#include").strip().strip('<>"')
        if path:
            # Inclusive end_line belongs to the last content byte, not to a
            # trailing newline the CST includes at EOF (EXP-006/007 P004).
            end_byte = node.end_byte
            if end_byte > node.start_byte and self.source[end_byte - 1:end_byte] in (b"\n", b"\r"):
                end_byte -= 1
            end_line = bisect_right(self.line_starts, end_byte)
            self.imports.append(ParsedImport(self.owner(), path, path,
                                             metadata={"start_line": self.line(node), "end_line": end_line,
                                                      "syntax": "preproc_include"}))

    def _call(self, node: Any) -> None:
        function = node.child_by_field_name("function")
        arguments = self._argument_identifiers(node, function)
        if self.language != "c":
            # A3 classification is a C semantic; other languages keep their
            # legacy callee_shape so the analysis-layer gates stay unchanged.
            # call_shape is the syntactic shape the resolver's local-lambda
            # gate (issue #227 C3) reads: only a bare identifier call may
            # bind a local lambda identity.
            metadata = {"syntax": "call_expression", "call_kind": "direct",
                        "callee_shape": "legacy",
                        "call_shape": self._call_shape(function),
                        "call_byte": node.start_byte}
            if function is not None and function.type == "field_expression":
                # #218: member call receiver type, when the receiver is a
                # simple local/parameter identifier with a named type. This
                # is syntax-level evidence only (no type inference); absent
                # when unknown, so the resolver stays fail-closed.
                receiver = function.child_by_field_name("argument")
                member = function.child_by_field_name("field")
                receiver_type = self._receiver_type(receiver)
                member_name = self.text(member) if member is not None else ""
                if receiver_type and member_name:
                    metadata["receiver_type"] = receiver_type
                    metadata["member_name"] = member_name
                    lexical_scope = self._lexical_scope()
                    if lexical_scope:
                        metadata["lexical_scope"] = lexical_scope
            elif metadata.get("call_shape") == "qualified":
                lexical_scope = self._lexical_scope()
                if lexical_scope:
                    metadata["lexical_scope"] = lexical_scope
        else:
            call_kind, callee_shape, callee_detail = self._classify_callee(function)
            metadata = {"syntax": "call_expression", "call_kind": call_kind,
                        "callee_shape": callee_shape, "call_byte": node.start_byte,
                        **callee_detail}
        if arguments:
            metadata["argument_identifiers"] = arguments
        target = self._normalize(self.text(function)).replace("::", ".")
        if target:
            self.references.append(ParsedReference(self.owner(), "CALLS", target,
                                                   start_line=self.line(node), end_line=self.line(node, end=True),
                                                   metadata=metadata))
        for child in node.named_children:
            if not self.same_node(child, function):
                self._walk(child)

    @staticmethod
    def _call_shape(function: Any | None) -> str:
        """Syntactic shape of a call expression's callee (issue #227 C3).

        Only ``identifier`` is a bare direct call that may bind a local
        lambda. Qualified / member / pointer forms keep their normal name
        lookup and must never be captured by short-name matching.
        """
        if function is None:
            return "missing"
        if function.type == "identifier":
            return "identifier"
        if function.type in {"qualified_identifier", "qualified_type_identifier",
                             "template_function", "namespace_identifier"}:
            return "qualified"
        if function.type == "field_expression":
            return "member"
        if function.type == "pointer_expression":
            return "pointer"
        if function.type == "parenthesized_expression":
            return "parenthesized"
        if function.type == "call_expression":
            return "nested_call"
        return "complex"

    def _classify_callee(self, function: Any | None) -> tuple[str, str, dict]:
        """Syntax-shape classification; indirect is never name-bound later."""
        if function is None:
            return "indirect", "missing", {}
        if function.type == "identifier":
            name = self.text(function)
            if name and name in self.local_callables:
                return "indirect", "identifier", {"callee_symbol": name}
            return "direct", "identifier", {}
        if function.type in {"qualified_identifier", "qualified_type_identifier",
                             "template_function", "namespace_identifier"}:
            return "direct", "qualified", {}
        if function.type == "field_expression":
            field = self.text(function.child_by_field_name("field"))
            receiver = self.text(function.child_by_field_name("argument"))
            return "indirect", "field_access", {"callee_symbol": receiver, "field": field}
        if function.type == "parenthesized_expression":
            inner = function.named_children[0] if function.named_children else None
            detail = {"callee_expression": self.text(function)}
            if inner is not None and inner.type == "pointer_expression":
                target = inner.named_children[0] if inner.named_children else None
                if target is not None and target.type == "identifier":
                    detail["callee_symbol"] = self.text(target)
            return "indirect", "deref" if inner is not None and inner.type == "pointer_expression" else "complex", detail
        if function.type == "subscript_expression":
            return "indirect", "subscript", {"callee_expression": self.text(function)}
        if function.type == "call_expression":
            return "indirect", "nested_call", {"callee_expression": self.text(function)}
        return "indirect", "complex", {"callee_expression": self.text(function)}

    def _argument_identifiers(self, node: Any, function: Any | None) -> list[str]:
        arguments = node.child_by_field_name("arguments")
        if arguments is None:
            return []
        names = []
        for child in arguments.named_children:
            if child.type == "identifier" and not self.same_node(child, function):
                name = self.text(child)
                if name:
                    names.append(name)
        return names[:8]

    def _declarator_name(self, node: Any | None) -> str:
        if node is None:
            return ""
        if node.type in {"identifier", "field_identifier", "type_identifier", "namespace_identifier", "operator_name"}:
            return self.text(node)
        if node.type in {"qualified_identifier", "qualified_type_identifier", "template_function"}:
            return self._normalize(self.text(node))
        for field in ("declarator", "name", "function"):
            child = node.child_by_field_name(field)
            result = self._declarator_name(child)
            if result:
                return result
        for child in node.named_children:
            result = self._declarator_name(child)
            if result:
                return result
        return ""

    def _split_qualified(self, name: str) -> tuple[list[str], str]:
        parts = [item for item in re.split(r"::|\.", name) if item]
        return parts[:-1], parts[-1] if parts else ""

    def _has_c_linkage(self, node: Any) -> bool:
        """Whether the function sits inside an ``extern "C"`` specification."""
        current = node.parent
        while current is not None:
            if current.type == "linkage_specification":
                for child in current.named_children:
                    if child.type == "string_literal" and self.text(child).strip() == '"C"':
                        return True
            current = current.parent
        return False

    def _signature(self, declarator: Any | None, name: str) -> str:
        function = self._find_function_declarator(declarator)
        if function is None:
            return "()"
        parameters = function.child_by_field_name("parameters")
        if parameters is None:
            return self._normalize(self.text(function)) or "()"
        suffix = self.source[parameters.end_byte:function.end_byte].decode("utf-8", "replace")
        return self._normalize(f"{self.text(parameters)} {suffix}")

    def _find_function_declarator(self, node: Any | None) -> Any | None:
        if node is None:
            return None
        if node.type == "function_declarator":
            return node
        for child in node.named_children:
            result = self._find_function_declarator(child)
            if result is not None:
                return result
        return None

    @staticmethod
    def _normalize(value: str) -> str:
        return " ".join(value.replace("\n", " ").split())


class CppTreeSitterParser:
    language = "cpp"
    extensions = CPP_EXTENSIONS

    def __init__(self, language: str = "cpp") -> None:
        if Language is None or tree_sitter_cpp is None or tree_sitter_c is None:
            raise RuntimeError("C/C++ Tree-sitter grammars are not installed; install tree-sitter-c and tree-sitter-cpp")
        grammar = tree_sitter_c.language() if language == "c" else tree_sitter_cpp.language()
        self.language = language
        self._parser = Parser(Language(grammar))

    def parse(self, path: Any, relative_path: str) -> ParsedFile:
        return self.parse_bytes(path.read_bytes(), relative_path).parsed

    def parse_bytes(self, source: bytes, relative_path: str, old_tree: Any | None = None, *, _a1_fallback_allowed: bool = True) -> ParseOutcome:
        tree = self._parser.parse(source) if old_tree is None else self._parser.parse(source, old_tree)
        changed_ranges = []
        if old_tree is not None:
            changed_ranges = [{"start_byte": item.start_byte, "end_byte": item.end_byte,
                               "start_point": tuple(item.start_point), "end_point": tuple(item.end_point)}
                              for item in old_tree.changed_ranges(tree)]
        outcome = ParseOutcome(CppExtractor(source, relative_path, self.language).extract(tree.root_node), tree, changed_ranges)
        # A1/M2 fallback (issue-pilot #166): giant-ERROR preprocessor breakage
        # recovery. Only for C/C++; fails safe (primary result preserved on any
        # exception); the stripped re-parse is non-recursive.
        if _a1_fallback_allowed and _a1_error_span(tree.root_node) > A1_FALLBACK_ERROR_THRESHOLD:
            try:
                stripped = _a1_strip_directives(source)
                stripped_outcome = self.parse_bytes(
                    stripped, relative_path, None, _a1_fallback_allowed=False
                )
                outcome = ParseOutcome(
                    _a1_merge_parsed(outcome.parsed, stripped_outcome.parsed),
                    tree,
                    changed_ranges,
                )
            except Exception:
                pass  # fail-safe: keep the primary parse untouched
        return outcome
