"""Opt-in command-site projection. Parse source text only, never run a command."""
from __future__ import annotations

import bisect
import json
import re
from dataclasses import dataclass, replace

from tree_sitter import Language, Parser

from .scanner import content_hash


def _text(node):
    return node.text.decode("utf-8", "replace") if node is not None else ""


def _field(node, key):
    return node.child_by_field_name(key) if node is not None else None


def _items(node):
    return [n for n in node.named_children if "comment" not in n.type] if node else []


def _walk(node):
    pending = [node]
    while pending:
        item = pending.pop()
        yield item
        pending.extend(reversed(item.named_children))


def _name(node):
    while node is not None:
        if node.type == "identifier":
            return _text(node)
        if node.type == "reference_declarator":
            node = node.named_children[-1]
        else:
            node = _field(node, "declarator") or _field(node, "name")
    return ""


@dataclass(frozen=True)
class _Value:
    text: str | None = None
    reason: str | None = None
    origins: tuple = ()
    items: tuple | None = None
    role: str = "string"
    capacity: int | None = None
    static_prefix: str = ""
    cwd_override: bool = False

    def with_origin(self, origin):
        if self.items is not None:
            return replace(self, items=tuple(i.with_origin(origin) for i in self.items))
        return replace(self, origins=(origin, *self.origins[:15]))

    def invalidated(self, reason):
        return _Value(reason=reason, role=self.role, origins=self.origins)


def _unknown(reason="unsupported_expression"):
    return _Value(reason=reason)


def _combine(parts, *, keep_prefix=False):
    if not parts:
        return _unknown()
    origins = tuple(o for p in parts for o in p.origins)[:16]
    fragments = []
    length = 0
    for part in parts:
        # Stop at the first gap. A later literal cannot close a dynamic token.
        fragment = part.text if part.text is not None else part.static_prefix
        length += len(fragment)
        if length > 16384:
            return _unknown("size_limit")
        fragments.append(fragment)
        if part.text is None:
            return _Value(reason=part.reason or "unsupported_expression", origins=origins,
                          static_prefix="".join(fragments) if keep_prefix else "")
    return _Value("".join(fragments), origins=origins)


_SYSTEM_APIS = {"system", "::system", "std::system"}
_FUNCTIONS = {"function_definition", "method_declaration", "constructor_declaration"}
_BLOCKS = {"compound_statement", "block", "declaration_list"}
_DECLS = {"declaration", "field_declaration", "local_variable_declaration"}
_BRANCHES = {"if_statement", "switch_statement", "switch_expression", "for_statement",
             "enhanced_for_statement", "while_statement", "do_statement", "try_statement",
             "conditional_expression", "ternary_expression", "preproc_if", "preproc_ifdef"}


class _File:
    def __init__(self, source, root, data=None):
        self.path = source.relative_path
        self.lang = source.language
        self.scopes = [{}]
        self.facts = []
        self.local = False
        self.conditional = 0
        self.hidden = set()
        self.written = set()
        self.macros = {}
        if data is None:
            data = source.path.read_bytes()
        starts = [0]
        offset = data.find(b"\n")
        while offset != -1:
            starts.append(offset + 1)
            offset = data.find(b"\n", offset + 1)
        self._line_starts = starts
        for node in _walk(root):
            if node.type in {"class_declaration", "interface_declaration", "record_declaration"}:
                self.hidden.add(_text(_field(node, "name")))
            elif node.type == "import_declaration":
                target = _text(node).removeprefix("import ").rstrip(";").strip()
                if not target.startswith("java.lang."):
                    self.hidden.add(target.split(".")[-1])
            elif node.type in {"function_definition", "preproc_function_def", "preproc_def"}:
                self.hidden.add(_name(node))
            elif node.type == "function_declarator" and node.parent.type == "declaration":
                # A project declaration is not proof of the library API.
                self.hidden.add(_name(node))
            elif node.type in {"assignment_expression", "update_expression"}:
                self.written.add(_text(_field(node, "left") or _field(node, "argument")))

    def _line_col(self, byte_offset):
        row = bisect.bisect_right(self._line_starts, byte_offset) - 1
        return row + 1, byte_offset - self._line_starts[row] + 1

    def lookup(self, name):
        return next((s[name] for s in reversed(self.scopes) if name in s), None)

    def set_existing(self, name, value):
        for scope in reversed(self.scopes):
            if name in scope:
                scope[name] = value
                break

    def origin(self, node, name, expr, kind):
        line, _ = self._line_col(node.start_byte)
        return {"file": self.path, "line": line, "name": name,
                "kind": kind, "expression": _text(expr)[:512]}

    def java_type(self, node, name):
        spelling = _text(node)
        return spelling == "java.lang." + name or (
            spelling == name and name not in self.hidden and self.lookup(name) is None)

    def operand(self, node, depth=0):
        val = self.value(node, depth)
        if val.text is None and not val.origins and val.items is None and node is not None:
            return val.with_origin(self.origin(node, "", node, "dynamic"))
        return val

    def vector(self, args, role, depth):
        values = tuple(self.operand(a, depth + 1) for a in args)
        if len(values) == 1 and values[0].role == "array":
            values = values[0].items or (values[0],)
        return _Value(items=values, role=role)

    def value(self, node, depth=0):
        if node is None or depth > 32 or node.has_error:
            return _unknown()
        kind = node.type
        if kind == "string_literal":
            raw = _text(node)
            if not raw.startswith('"') or len(raw) > 16384:
                return _unknown("unsupported_literal")
            try:
                literal = json.loads(raw)
                literal.encode("utf-8")
            except ValueError:
                return _unknown("unsupported_literal")
            if "\x00" in literal:
                return _unknown("embedded_nul")
            return _Value(literal, origins=(self.origin(node, "", node, "literal"),))
        if kind == "identifier":
            return self.lookup(_text(node)) or _unknown("unknown_identifier")
        if kind == "parenthesized_expression" and len(_items(node)) == 1:
            return self.value(_items(node)[0], depth + 1)
        if kind == "concatenated_string":
            return _combine([self.value(n, depth + 1) for n in _items(node)])
        if kind == "binary_expression" and _text(_field(node, "operator")) == "+":
            if self.lang != "c":
                parts = [self.operand(_field(node, k), depth + 1) for k in ("left", "right")]
                # Literal + integer can be pointer arithmetic in C++.
                if self.lang == "cpp" and any(p.role == "cpp_string" for p in parts):
                    return replace(_combine(parts, keep_prefix=True), role="cpp_string")
                return _combine(parts)
        if kind == "array_creation_expression":
            return self.value(_field(node, "value"), depth + 1)
        if kind == "array_initializer":
            return self.vector(_items(node), "array", depth)
        args = _items(_field(node, "arguments"))
        if kind == "object_creation_expression" and self.java_type(
                _field(node, "type"), "ProcessBuilder"):
            return self.vector(args, "builder", depth)
        if kind == "method_invocation":
            obj = _field(node, "object")
            method = _text(_field(node, "name"))
            if method == "getRuntime" and not args and self.java_type(obj, "Runtime"):
                return _Value(role="runtime")
            if method in {"command", "directory"} and args:
                builder = self.value(obj, depth + 1)
                if builder.role == "builder":
                    if method == "directory":
                        return replace(builder, cwd_override=_text(args[0]) != "null")
                    return replace(self.vector(args, "builder", depth),
                                   cwd_override=builder.cwd_override)
        if kind == "call_expression":
            fn = _field(node, "function")
            if _text(fn) in {"getenv", "std::getenv"}:
                return _unknown("external_config")
            if self.lang == "cpp":
                if _text(fn) == "std::string" and len(args) == 1:
                    return replace(self.value(args[0], depth + 1), role="cpp_string")
                if _text(_field(fn, "field")) == "c_str" and not args:
                    return replace(self.value(_field(fn, "argument"), depth + 1), role="string")
        return _unknown()

    def declare(self, node):
        java = self.lang == "java"
        decl_type = _text(_field(node, "type"))
        for decl in node.children_by_field_name("declarator"):
            name = _name(decl)
            if not name or decl.type == "function_declarator":
                continue
            init = _field(decl, "value")
            raw = _field(decl, "declarator") if decl.type == "init_declarator" else decl
            if not self.local and ((not java and name in self.written) or not any(
                    re.search(r"\b(?:final|const|constexpr)\b", _text(c))
                    for c in _items(node) if c.type in {"modifiers", "type_qualifier"})):
                val = _unknown("mutable_global")
            elif (decl_type == "std::string" and init is not None
                  and init.type == "argument_list" and len(_items(init)) == 1):
                val = self.value(_items(init)[0])
            elif init is None:
                val = _unknown("uninitialized")
            else:
                val = self.value(init)
            if init and init.type == "identifier" and val.role in {"builder", "array"}:
                val = val.invalidated("mutable_alias")
                self.set_existing(_text(init), val)
            if not java and raw.type == "array_declarator" and decl_type == "char":
                size = _text(_field(raw, "size"))
                if re.fullmatch(r"[1-9][0-9]{0,7}", size):
                    val = replace(val, capacity=int(size))
                    if val.text is not None and len(val.text.encode()) >= val.capacity:
                        val = _unknown("unterminated_buffer")
            if decl_type == "std::string":
                val = replace(val, role="cpp_string")
            if java and decl_type == "String[]" and val.items is None:
                val = replace(val, role="array")
            origin = self.origin(decl, name, init, "local" if self.local else "global")
            self.scopes[-1][name] = val.with_origin(origin)

    def format_buffer(self, node, args):
        if len(args) < 3 or args[0].type != "identifier":
            return
        name = _text(args[0])
        buf = self.lookup(name)
        if not buf:
            return
        self.set_existing(name, buf.invalidated("unproven_format"))
        if self.conditional:
            return
        bound = re.sub(r"\s+", "", _text(args[1]))
        if bound == "sizeof(" + name + ")":
            limit = buf.capacity
        elif re.fullmatch(r"[1-9][0-9]{0,7}", bound):
            limit = int(bound)
        else:
            return
        fmt = self.value(args[2])
        if not limit or not buf.capacity or limit > buf.capacity or fmt.text is None:
            return
        tokens = re.split(r"(%s|%%)", fmt.text)
        if tokens.count("%s") != len(args) - 3 or any("%" in t for t in tokens[::2]):
            return
        params = iter(args[3:])
        result = _combine([self.operand(next(params)) if t == "%s"
                           else _Value("%" if t == "%%" else t) for t in tokens],
                          keep_prefix=True)
        if result.text is None:
            # snprintf writes at most limit - 1 bytes. Only an ASCII prefix
            # including the separator can prove a complete script token.
            prefix = result.static_prefix
            result = replace(result, static_prefix=prefix[:limit - 1] if prefix.isascii() else "")
        elif not result.text.isascii() or len(result.text) >= limit:
            return
        result = replace(result, capacity=buf.capacity,
                         origins=(*buf.origins, *fmt.origins, *result.origins))
        self.set_existing(name, result.with_origin(self.origin(node, name, node, "snprintf")))

    def emit(self, node, api, args, *, cwd_override=False):
        line, column = self._line_col(node.start_byte)
        arguments = [
            {"index": i, "value": arg.text,
             "reason": None if arg.text is not None else (arg.reason or "unknown"),
             "sources": list(arg.origins),
             **({"static_prefix": arg.static_prefix} if arg.static_prefix else {})}
            for i, arg in enumerate(args)
        ]
        self.facts.append({
            "id": f"execution:{self.path}:{node.start_byte}:{api}",
            "kind": "call_site", "file": self.path, "line": line,
            "column": column, "language": self.lang,
            "exec_api": api, "arguments": arguments,
            **({"cwd_override": True} if cwd_override else {}),
            "boundary_reason": next((a["reason"] for a in arguments if a["reason"]), None),
        })

    def macro_part(self, node):
        name = _text(node)
        ref = self.origin(node, name, node, "macro_reference")
        definition = self.macros.get(name)
        if definition is None:
            return _Value(reason="unknown_macro", origins=(ref,))
        value = _field(definition, "value")
        origins = (ref, self.origin(definition, name, value, "macro_definition"))
        # Only a single plain string is provable without preprocessing.
        match = re.fullmatch(r'"([^"\\\r\n\x00]*)"', _text(value).strip())
        if match and not definition.has_error:
            return _Value(match[1], origins=origins)
        return _Value(reason="unsupported_macro", origins=origins)

    def system_concat(self, node):
        # The C++ grammar can put adjacent macro names inside ERROR, either
        # beside the literal or inside concatenated_string. Inspect unnamed
        # tokens too: a comma, operator or missing delimiter rules this out.
        args = _field(node, "arguments")
        function = _field(node, "function")
        if (args is None or function.has_error
                or [c for c in node.children if c.type != "comment"] != [function, args]):
            return None
        children = args.children
        if (len(children) < 3 or children[0].type != "(" or children[-1].type != ")"
                or children[0].is_missing or children[-1].is_missing):
            return None
        pending = children[-2:0:-1]
        parts = []
        kinds = set()
        while pending:
            part = pending.pop()
            if part.type == "comment":
                continue
            if part.type in {"ERROR", "concatenated_string"} and part.child_count:
                pending.extend(reversed(part.children))
                continue
            if part.type not in {"identifier", "string_literal"} or part.has_error or part.is_missing:
                return None
            if (node.has_error and part.type == "identifier"
                    and self.lookup(_text(part)) is not None):
                # An adjacent local variable is not evidence of a macro.
                return None
            kinds.add(part.type)
            parts.append(part)
        if len(kinds) != 2:
            return None
        return _combine([self.macro_part(p) if p.type == "identifier" else self.value(p)
                         for p in parts])

    def call(self, node):
        args = _items(_field(node, "arguments"))
        if node.type == "method_invocation":
            obj = _field(node, "object")
            name = _text(_field(node, "name"))
            receiver = self.value(obj)
            if name == "exec" and receiver.role == "runtime" and args:
                cmd = self.value(args[0])
                self.emit(node, "Runtime.exec", cmd.items or (cmd,),
                          cwd_override=len(args) >= 3 and _text(args[2]) != "null")
            elif receiver.role == "builder":
                if name == "start" and not args:
                    self.emit(node, "ProcessBuilder.start", receiver.items or (
                        _unknown(receiver.reason or "missing_command"),),
                        cwd_override=receiver.cwd_override)
                elif name == "directory" and args:
                    override = self.conditional or _text(args[0]) != "null"
                    self.set_existing(_text(obj), replace(receiver, cwd_override=bool(override)))
                elif name == "command" and args:
                    command = (receiver.invalidated("conditional_command")
                               if self.conditional else self.value(node))
                    self.set_existing(_text(obj), command)
            return
        function = _field(node, "function")
        if function is None:
            return
        if function.type == "field_expression":
            target = _text(_field(function, "argument"))
            current = self.lookup(target)
            if current and _text(_field(function, "field")) not in {
                    "c_str", "size", "length", "empty"}:
                self.set_existing(target, current.invalidated("possible_write"))
            return
        fn = _text(function)
        if not args or fn.removeprefix("::") in self.hidden or self.lookup(fn) is not None:
            return
        if fn in _SYSTEM_APIS:
            command = self.system_concat(node)
            if command is not None:
                self.emit(node, fn.removeprefix("::"), [command])
            elif not node.has_error and len(args) == 1:
                self.emit(node, fn.removeprefix("::"), [self.value(args[0])])
        elif fn in {"snprintf", "std::snprintf"}:
            self.format_buffer(node, args)
        elif fn in {"popen", "::popen"}:
            if len(args) == 2:
                self.emit(node, "popen", [self.value(args[0])])
        elif fn not in {"printf", "puts", "std::string"}:
            for arg in args:
                if arg.type == "identifier":
                    value = self.lookup(_text(arg))
                    if value and value.capacity:
                        self.set_existing(_text(arg), value.invalidated("possible_write"))

    def visit(self, node):
        kind = node.type
        # Track only preceding, unconditional, file-local object definitions.
        if kind in {"preproc_def", "preproc_function_def"}:
            name = _text(_field(node, "name"))
            if kind == "preproc_def" and not self.conditional:
                self.macros[name] = node
            else:
                self.macros.pop(name, None)
            return
        if kind in {"preproc_include", "preproc_call"}:
            # An include or opaque directive can change bindings.
            arg = _text(_field(node, "argument")).strip()
            if _text(_field(node, "directive")) == "#undef" and arg.isidentifier():
                self.macros.pop(arg, None)
            else:
                self.macros.clear()
            return
        if kind in {"comment", "line_comment", "block_comment", "string_literal",
                    "sizeof_expression", "decltype", "alignof_expression", "static_assert_declaration",
                    "ERROR"}:
            return
        if kind == "class_body":
            # Java fields are visible in methods declared earlier in the class.
            self.scopes.append({})
            for field in node.named_children:
                if field.type == "field_declaration":
                    self.declare(field)
            for member in node.named_children:
                if member.type != "field_declaration":
                    self.visit(member)
            self.scopes.pop()
            return
        if kind in _FUNCTIONS:
            previous, outer = self.local, self.scopes
            self.scopes = [s.copy() for s in outer]
            self.local = True
            self.scopes.append({})
            signature = _field(node, "parameters") or _field(node, "declarator")
            if signature:
                for parameter in _walk(signature):
                    if parameter.type in {"parameter_declaration", "formal_parameter",
                                           "spread_parameter", "optional_parameter_declaration"}:
                        name = _name(parameter)
                        if name:
                            val = _unknown("runtime_parameter").with_origin(
                                self.origin(parameter, name, parameter, "parameter"))
                            if _text(_field(parameter, "type")) == "std::string":
                                val = replace(val, role="cpp_string")
                            self.scopes[-1][name] = val
            body = _field(node, "body")
            if body:
                self.visit(body)
            self.scopes = outer
            self.local = previous
            return
        if kind in _DECLS:
            self.declare(node)
        if kind in {"assignment_expression", "update_expression"}:
            lhs = _field(node, "left") or _field(node, "argument")
            if lhs is None and _items(node):
                lhs = _items(node)[0]
            if lhs and lhs.type in {"array_access", "subscript_expression"}:
                lhs = _field(lhs, "array") or _field(lhs, "argument")
            name = _text(lhs)
            old = self.lookup(name)
            if old:
                self.set_existing(name, old.invalidated("reassigned"))
        if kind in {"method_invocation", "call_expression"} and self.local:
            recover = (node.has_error and kind == "call_expression"
                       and _text(_field(node, "function")) in _SYSTEM_APIS)
            if not node.has_error or recover:
                self.call(node)
        if kind in _BLOCKS or kind in _BRANCHES:
            self.scopes.append({})
        if kind in _BRANCHES:
            self.conditional += 1
        for child in node.named_children:
            self.visit(child)
        if kind in _BRANCHES:
            self.conditional -= 1
        if kind in _BLOCKS or kind in _BRANCHES:
            self.scopes.pop()


def extract_execution_arguments(sources):
    """Rebuild only the derived execution facts from the scanned snapshot."""
    import tree_sitter_c
    import tree_sitter_cpp
    import tree_sitter_java

    grammars = {"c": tree_sitter_c, "cpp": tree_sitter_cpp, "java": tree_sitter_java}
    parsers = {}
    facts = []
    for source in sources:
        lang = source.language
        if lang not in grammars:
            continue
        data = source.path.read_bytes()
        if content_hash(data) != source.source_hash:
            raise ValueError(f"execution source changed during build: {source.relative_path}")
        # A cheap necessary condition avoids a second AST for unrelated files.
        names = (b"exec", b"start") if lang == "java" else (b"system", b"popen")
        if not any(name in data for name in names):
            continue
        if lang not in parsers:
            parsers[lang] = Parser(Language(grammars[lang].language()))
        root = parsers[lang].parse(data).root_node
        extractor = _File(source, root, data)
        extractor.visit(root)
        facts.extend(extractor.facts)
    return facts
