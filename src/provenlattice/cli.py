from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path
from pprint import pprint

from .context_budget import canonical_serialize
from .graph import StaleGraphError, full_index
from .incremental import incremental_update
from .knowledge import index_knowledge
from .analysis_query import query_analysis
from .defect_query import query_defect_candidates
from .execution_query import query_execution
from .explorer import OPERATIONS as EXPLORER_OPERATIONS
from .explorer import explore as run_explorer
from .orchestrator import AnalysisRequestError, analyze_scope
from .query import COMPOSITE_SCHEMA, GraphQuery
from .retrieval import ALL_MODES
from .shard import BuildAwareShardStrategy, DirectoryShardStrategy, StructuralShardStrategy


ANALYSIS_FEATURES_HELP = (
    "Optional derived function analysis; use ast for function structure and call "
    "locations, or cfg for branches, loops, fallthrough, and early returns. "
    "Use comma-separated features. Omit to keep base evidence unchanged."
)


def _non_negative_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"expected an integer: {value!r}") from error
    if parsed < 0:
        raise argparse.ArgumentTypeError(f"expected a non-negative integer: {value!r}")
    return parsed


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"expected an integer: {value!r}") from error
    if parsed < 1:
        raise argparse.ArgumentTypeError(f"expected a positive integer: {value!r}")
    return parsed


def _bool_choice(value: str) -> bool:
    lowered = value.strip().lower()
    if lowered in {"true", "1", "yes"}:
        return True
    if lowered in {"false", "0", "no"}:
        return False
    raise argparse.ArgumentTypeError(f"expected true/false: {value!r}")


def _json_object(value: str) -> dict:
    try:
        parsed = json.loads(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"expected a JSON object: {value!r}") from error
    if not isinstance(parsed, dict):
        raise argparse.ArgumentTypeError(f"expected a JSON object: {value!r}")
    return parsed


def _add_analysis_options(command: argparse.ArgumentParser, *, multi_target: bool) -> None:
    command.add_argument("--analysis", metavar="FEATURES", default=None,
                         help=ANALYSIS_FEATURES_HELP)
    if multi_target:
        command.add_argument(
            "--analysis-symbol-id", metavar="SYMBOL_ID", default=None,
            help=("Required with --analysis: exact symbol_id from this command's returned "
                  "bundle. Only that symbol is analyzed; results are never analyzed automatically."),
        )

def _database(args: argparse.Namespace) -> Path:
    if args.database:
        return Path(args.database)
    repo = Path(getattr(args, "repo", ".")).resolve()
    return repo / ".provenlattice" / "codegraph.db"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="provenlattice")
    subparsers = parser.add_subparsers(dest="command", required=True)

    def command(name: str) -> argparse.ArgumentParser:
        child = subparsers.add_parser(name)
        child.add_argument("--database")
        child.add_argument("--json", action="store_true")
        child.add_argument(
            "--include-execution", action="store_true", dest="include_execution",
            help="explicitly read same-generation execution-extension assets (default off)")
        return child

    index = command("index")
    index.add_argument("repo")
    index.add_argument("--shard-strategy", choices=("directory", "build-aware", "structural"), default="directory")
    index.add_argument(
        "--build-execution", action="store_true",
        help="build the isolated execution-extension assets after the base graph (default off)")
    update = command("update")
    update.add_argument("repo", nargs="?", default=".")
    update.add_argument("--shard-strategy", choices=("directory", "build-aware", "structural"), default="directory")
    update.add_argument(
        "--build-execution", action="store_true",
        help="build/refresh the isolated execution-extension assets (default off)")
    knowledge = command("knowledge")
    knowledge.add_argument("repo", nargs="?", default=".")
    knowledge.add_argument("--full", action="store_true", help="rebuild all knowledge documents")
    analyze = command("analyze")
    analyze.add_argument("repo")
    analyze.add_argument("--scope", required=True)
    analyze.add_argument("--features", required=True)
    analysis_query = command("analysis")
    analysis_query.add_argument("repo")
    analysis_query.add_argument("--feature", required=True)
    analysis_selectors = analysis_query.add_mutually_exclusive_group(required=True)
    analysis_selectors.add_argument("--symbol-id")
    analysis_selectors.add_argument("--file-path")
    defect_query_cmd = command("defect")
    defect_query_cmd.add_argument("repo")
    defect_query_cmd.add_argument(
        "--type", default="all",
        help="defect query: all, or one of resource_lifetime, lock_order, "
             "race_condition, null_flow, use_after_free, double_free, "
             "taint_path, error_handling, mismatched_free, integer_overflow, "
             "invalid_free, out_of_bounds_write, out_of_bounds_read, "
             "uninitialized_use, uninitialized_buffer "
             "(or a matrix key 3.1/4.1/4.2/4.3/9.1/taint)")
    defect_query_cmd.add_argument(
        "--category", default=None,
        help="run one or more defect categories (comma-separated): "
             "memory, concurrency, dataflow, reliability, all; "
             "mutually exclusive with --type")
    defect_query_cmd.add_argument("--subject", default=None)
    defect_query_cmd.add_argument("--max-hops", type=int, default=64)
    defect_query_cmd.add_argument("--max-paths", type=int, default=8)
    defect_query_cmd.add_argument(
        "--max-candidates", type=int, default=20,
        help="budget cap: truncation is reported, never hidden as an empty result")
    defect_query_cmd.add_argument(
        "--include-test", action="store_true",
        help="keep candidates owned by test code (default: production only; "
             "every candidate carries an is_test marker either way)")
    defect_query_cmd.add_argument(
        "--allow-partial", action="store_true",
        help="return candidates from covered files when the only stale reason is "
             "files_not_covered; uncovered files are reported in coverage.partial_stale. "
             "Default stays fail-closed")
    explore_cmd = command("explore")
    explore_cmd.add_argument("repo")
    explore_cmd.add_argument(
        "--operation", required=True, choices=EXPLORER_OPERATIONS,
        help="read-only Explorer operation (no SQL accepted)")
    explore_cmd.add_argument("--name")
    explore_cmd.add_argument("--qualified-name")
    explore_cmd.add_argument("--kind")
    explore_cmd.add_argument("--anchor")
    explore_cmd.add_argument("--direction", choices=("in", "out", "both"))
    explore_cmd.add_argument("--edge-types", default=None)
    explore_cmd.add_argument("--depth", type=_non_negative_int, default=None)
    explore_cmd.add_argument("--limit", type=_non_negative_int, default=None)
    explore_cmd.add_argument("--cursor", type=_non_negative_int, default=None)
    explore_cmd.add_argument("--max-hops", type=_non_negative_int, default=None)
    explore_cmd.add_argument("--max-nodes", type=_non_negative_int, default=None)
    explore_cmd.add_argument("--max-edges", type=_non_negative_int, default=None)
    explore_cmd.add_argument("--max-evidence", type=_non_negative_int, default=None)
    explore_cmd.add_argument("--max-symbols", type=_non_negative_int, default=None)
    explore_cmd.add_argument("--max-sections", type=_non_negative_int, default=None)
    explore_cmd.add_argument("--include-test", action="store_true")
    explore_cmd.add_argument("--include-ambiguous", action="store_true")
    explore_cmd.add_argument("--node-kind")
    explore_cmd.add_argument("--edge-type")
    explore_cmd.add_argument("--by", choices=("kind", "edge_type", "language", "is_test"))
    explore_cmd.add_argument("--is-test", type=_bool_choice, default=None)
    explore_cmd.add_argument("--analysis", default=None)
    concurrency_profile_cmd = command("concurrency-profile")
    concurrency_profile_cmd.add_argument("repo")
    concurrency_profile_cmd.add_argument(
        "--profile", default="concurrency-v1",
        help="explicit concurrency Profile to run (registry key)")
    concurrency_profile_cmd.add_argument(
        "--scope", default=None,
        help="repo-relative scope to plan/run; defaults to the Profile's requested_scope")
    command("status")
    java_semantic_cmd = command("java-semantic")
    java_semantic_cmd.add_argument("repo")
    java_semantic_cmd.add_argument(
        "--classpath-manifest", default=None,
        help="P2-C manifest file (project:<path> / dep:<path> lines); "
             "omit for an empty classpath")
    java_semantic_cmd.add_argument("--xmx", default="1g")
    java_semantic_cmd.add_argument("--timeout", type=int, default=900)
    java_semantic_cmd.add_argument(
        "--mode", choices=("stats", "full"), default="full",
        help="stats: summary only; full: per-call-site bindings + L1 merge audit")
    java_semantic_cmd.add_argument(
        "--status-only", action="store_true",
        help="report analyzer availability without running JDT")
    symbol = command("symbol")
    symbol.add_argument("name")
    definition = command("definition")
    definition.add_argument("symbol")
    callers = command("callers")
    callers.add_argument("symbol")
    callers.add_argument(
        "--include-ambiguous", action="store_true",
        help="also return ambiguous candidate callers from raw_references "
             "(evidence_level=candidate; default off)")
    callers.add_argument(
        "--include-test", action="store_true",
        help="include callers classified as test code (default: production only)")
    callees = command("callees")
    callees.add_argument("symbol")
    references = command("references")
    references.add_argument("symbol")
    raw_references = command("raw-references")
    raw_references.add_argument("raw_name")
    raw_references.add_argument(
        "--match", choices=("exact", "prefix", "substring"), default="exact",
        help="case-sensitive raw-name match mode (default: exact)")
    raw_references.add_argument("--file-id")
    raw_references.add_argument("--owner-symbol-id")
    raw_references.add_argument("--resolved-symbol-id")
    raw_references.add_argument(
        "--status", choices=("resolved", "ambiguous", "unresolved"))
    raw_references.add_argument(
        "--limit", type=_non_negative_int, default=20,
        help="maximum returned records (default: 20)")
    raw_references.add_argument(
        "--max-bytes", type=_non_negative_int, default=None,
        help="maximum serialized data+evidence payload; envelope not counted")
    dependencies = command("dependencies")
    dependencies.add_argument("shard")
    dependents = command("dependents")
    dependents.add_argument("shard")
    document = command("document")
    document.add_argument("anchor")
    implemented = command("implemented")
    implemented.add_argument("requirement")
    requirements = command("requirements")
    requirements.add_argument("symbol")
    evidence = command("evidence")
    evidence.add_argument("--status", choices=("resolved", "ambiguous", "unresolved"))
    shard = command("shard")
    shard.add_argument("name")
    subgraph = command("subgraph")
    subgraph.add_argument("anchor")
    subgraph.add_argument("--max-hops", type=int, default=2)
    subgraph.add_argument("--max-nodes", type=int, default=100)

    def evidence_command(name: str, aliases: list[str] | None = None) -> argparse.ArgumentParser:
        child = subparsers.add_parser(name, aliases=aliases or [])
        child.add_argument("anchor")
        child.add_argument("--database")
        child.add_argument("--json", action="store_true")
        child.add_argument("--max-evidence", type=int, default=20)
        child.add_argument("--max-symbols", type=int, default=8)
        child.add_argument("--max-edges", type=int, default=12)
        child.add_argument("--max-sections", type=int, default=6)
        child.add_argument("--max-primary", type=int)
        child.add_argument("--max-supporting", type=int)
        child.add_argument("--max-total", type=int)
        child.add_argument("--bundle-profile", choices=(
            "generic", "document_to_code", "code_to_document", "module_understanding"),
            default=None)
        child.add_argument("--focus-term", action="append", default=[],
                           help="task-specific term used only for bundle ranking; repeatable")
        return child

    explain_symbol_cmd = evidence_command("explain-symbol", ["explain_symbol"])
    _add_analysis_options(explain_symbol_cmd, multi_target=False)
    evidence_command("explain-module", ["explain_module"])
    find_related_code_cmd = evidence_command("find-related-code", ["find_related_code"])
    _add_analysis_options(find_related_code_cmd, multi_target=True)
    find_related_documents_cmd = evidence_command(
        "find-related-documents", ["find_related_documents"])
    _add_analysis_options(find_related_documents_cmd, multi_target=False)
    evidence_command("trace-evidence", ["trace_evidence"])
    task_context = command("task-context")
    task_context.add_argument("symbol")
    task_context.add_argument("--expected-base-commit")
    retrieval = command("retrieval")
    retrieval.add_argument("task_text")
    retrieval.add_argument(
        "--mode", choices=("all", "identifier", "path", "text"), default="all",
        help="retrieval modes (default: all three)")
    retrieval.add_argument(
        "--limit", type=_positive_int, default=15,
        help="maximum returned candidates (default: 15)")
    retrieval.add_argument(
        "--identifier", action="append", dest="identifiers", default=[],
        help="explicit identifier (repeatable); probed before derived terms")
    context_budget = command("context-budget")
    context_budget.add_argument(
        "--candidates-file", required=True,
        help="JSON file with a candidate list (or {\"candidates\": [...]})")
    context_budget.add_argument(
        "--budget", type=_non_negative_int, default=6000,
        help="context budget in bytes (default: 6000)")
    composite_query = command("composite-query")
    composite_query.add_argument("query", help="explicit symbol or task text")
    composite_query.add_argument(
        "--query-type", required=True, choices=("symbol", "task"),
        help="explicit input mode: symbol or task (never guessed)")
    composite_query.add_argument(
        "--intent", choices=("locate", "context", "relations"), default=None,
        help="optional intent echo (locate/context/relations)")
    composite_query.add_argument(
        "--include-source", type=_bool_choice, default=True,
        help="include source spans/slices (true/false; default: true)")
    composite_query.add_argument(
        "--include-callers", action="store_true",
        help="include one-hop callers (symbol mode; default off)")
    composite_query.add_argument(
        "--include-callees", action="store_true",
        help="include one-hop callees (symbol mode; default off)")
    composite_query.add_argument(
        "--include-references", action="store_true",
        help="include bounded references list (symbol mode; default off)")
    composite_query.add_argument(
        "--candidate-limit", type=_positive_int, default=None,
        help="candidate / relation list cap (default: 15)")
    composite_query.add_argument(
        "--context-budget", type=_non_negative_int, default=None,
        help="byte budget delegated to PL-03 context-budget (default: 6000)")
    composite_query.add_argument(
        "--continuation", type=_json_object, default=None,
        help="pagination cursor from a previous composite-query result (JSON object)")
    execution = command("execution")
    execution.add_argument("repo", nargs="?", default=".")
    execution.add_argument("--file", default=None)
    execution.add_argument("--prefix", default=None)
    execution.add_argument("--line", type=_non_negative_int, default=None)
    execution.add_argument(
        "--status", choices=("resolved", "candidate", "unresolved"), default=None)
    execution.add_argument("--site", default=None)
    execution.add_argument("--limit", type=_non_negative_int, default=None)
    execution.add_argument("--offset", type=_non_negative_int, default=0)
    return parser


_NO_EXECUTION_ATTACH = {
    "index", "update", "knowledge", "analyze", "analysis", "defect",
    "concurrency-profile", "java-semantic", "execution",
}


def run(args: argparse.Namespace) -> dict:
    result = _run(args)
    if (getattr(args, "include_execution", False)
            and args.command not in _NO_EXECUTION_ATTACH
            and isinstance(result, dict) and "execution" not in result):
        result = dict(result)
        result["execution"] = query_execution(_database(args), enabled=True)
    return result


def _run(args: argparse.Namespace) -> dict:
    database = _database(args)
    strategy_name = getattr(args, "shard_strategy", "directory")
    strategy = {
        "directory": DirectoryShardStrategy,
        "build-aware": BuildAwareShardStrategy,
        "structural": StructuralShardStrategy,
    }[strategy_name]()
    if args.command == "index":
        return full_index(args.repo, database, strategy=strategy,
                          build_execution=getattr(args, "build_execution", False))
    if args.command == "update":
        return incremental_update(args.repo, database, strategy=strategy,
                                  build_execution=getattr(args, "build_execution", False))
    if args.command == "knowledge":
        return index_knowledge(args.repo, database, incremental=not args.full)
    if args.command == "analyze":
        try:
            return analyze_scope(args.repo, args.scope, args.features, database)
        except AnalysisRequestError as error:
            return {
                "status": "failed",
                "error": {"code": error.code, "detail": error.detail},
                "scope": args.scope,
                "requested_features": [
                    item.strip() for item in args.features.split(",") if item.strip()
                ],
            }
    if args.command == "analysis":
        try:
            return query_analysis(
                args.repo, args.feature,
                file_path=args.file_path, symbol_id=args.symbol_id, database=database,
            )
        except AnalysisRequestError as error:
            return {
                "status": "failed",
                "error": {"code": error.code, "detail": error.detail},
                "feature": args.feature,
                "selector": {"symbol_id": args.symbol_id, "file_path": args.file_path},
            }
    if args.command == "defect":
        try:
            return query_defect_candidates(
                args.repo, defect_type=args.type, category=args.category,
                subject=args.subject,
                max_hops=args.max_hops, max_paths=args.max_paths,
                max_candidates=args.max_candidates, database=database,
                allow_partial=args.allow_partial,
                include_test=getattr(args, "include_test", False),
            )
        except AnalysisRequestError as error:
            return {
                "status": "failed",
                "error": {"code": error.code, "detail": error.detail},
                "defect_type": args.type,
                "category": args.category,
            }
    if args.command == "explore":
        params = {
            key: getattr(args, key)
            for key in (
                "name", "qualified_name", "kind", "anchor", "direction",
                "edge_types", "depth", "limit", "cursor", "max_hops",
                "max_nodes", "max_edges", "max_evidence", "max_symbols",
                "max_sections", "node_kind", "edge_type", "by", "is_test",
                "analysis",
            )
            if getattr(args, key, None) is not None
        }
        for key in ("include_test", "include_ambiguous"):
            if getattr(args, key, False):
                params[key] = True
        return run_explorer(
            args.repo, args.operation, database=database, **params)
    if args.command == "concurrency-profile":
        from .concurrency_profile import run_concurrency_profile
        return run_concurrency_profile(
            args.repo, args.profile, database=database, scope=args.scope)
    if args.command == "java-semantic":
        from . import java_semantic as jsem

        if args.status_only:
            return jsem.availability()
        result = jsem.run_jdt_analysis(
            args.repo, classpath_manifest=args.classpath_manifest,
            xmx=args.xmx, timeout_s=args.timeout, mode=args.mode)
        payload = result.to_dict()
        if result.status == "available" and args.mode == "full":
            database = Path(args.database) if args.database else Path(args.repo) / ".provenlattice" / "codegraph.db"
            if database.exists():
                payload["merge_audit"] = jsem.merge_with_l1(result, database)
        return payload
    if args.command == "execution":
        return query_execution(
            database, enabled=getattr(args, "include_execution", False),
            file=args.file, path_prefix=args.prefix, line=args.line,
            status=args.status, site=args.site, limit=args.limit,
            offset=args.offset)
    if args.command == "task-context":
        if not database.exists():
            return {"version": "task-context-v0", "status": "not_built", "anchor": args.symbol}
        try:
            with GraphQuery(database) as query:
                result = query.task_context(args.symbol)
        except StaleGraphError as error:
            return {"version": "task-context-v0", "status": "stale", "anchor": args.symbol,
                    "error": {"code": "stale_graph", "detail": str(error),
                              "freshness": error.freshness}}
        except sqlite3.DatabaseError:
            return {"version": "task-context-v0", "status": "corrupt", "anchor": args.symbol}
        expected = args.expected_base_commit
        if expected and result.get("status") == "available" and result.get("base_commit") != expected:
            return {"version": "task-context-v0", "status": "stale", "anchor": args.symbol,
                    "expected_base_commit": expected, "actual_base_commit": result.get("base_commit")}
        return result
    if args.command == "retrieval":
        if not database.exists():
            return {"schema": "pl-01-retrieval-v1", "status": "not_built",
                    "task_text": args.task_text}
        try:
            with GraphQuery(database) as query:
                result = query.retrieve(
                    args.task_text,
                    identifiers=args.identifiers,
                    modes={"all": ALL_MODES, "identifier": ("identifier",),
                           "path": ("path",), "text": ("text",)}[args.mode],
                    limit=args.limit,
                )
        except StaleGraphError as error:
            return {"schema": "pl-01-retrieval-v1", "status": "stale",
                    "task_text": args.task_text,
                    "error": {"code": "stale_graph", "detail": str(error),
                              "freshness": error.freshness}}
        except sqlite3.DatabaseError:
            return {"schema": "pl-01-retrieval-v1", "status": "corrupt",
                    "task_text": args.task_text}
        return result
    if args.command == "context-budget":
        candidates_file = Path(args.candidates_file)
        if not candidates_file.exists():
            return {"schema": "pl-03-context-budget-v1", "status": "error",
                    "error": {"code": "candidates_file_missing",
                              "detail": str(candidates_file)}}
        try:
            payload = json.loads(candidates_file.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as error:
            return {"schema": "pl-03-context-budget-v1", "status": "error",
                    "error": {"code": "candidates_file_invalid", "detail": str(error)}}
        candidates = payload.get("candidates") if isinstance(payload, dict) else payload
        if not isinstance(candidates, list):
            return {"schema": "pl-03-context-budget-v1", "status": "error",
                    "error": {"code": "candidates_invalid",
                              "detail": "expected a list or {\"candidates\": [...]}"}}
        if not database.exists():
            return {"schema": "pl-03-context-budget-v1", "status": "not_built"}
        try:
            with GraphQuery(database) as query:
                result = query.assemble_context(candidates, args.budget)
        except ValueError as error:
            return {"schema": "pl-03-context-budget-v1", "status": "error",
                    "error": {"code": "invalid_input", "detail": str(error)}}
        except StaleGraphError as error:
            return {"schema": "pl-03-context-budget-v1", "status": "stale",
                    "error": {"code": "stale_graph", "detail": str(error),
                              "freshness": error.freshness}}
        except sqlite3.DatabaseError:
            return {"schema": "pl-03-context-budget-v1", "status": "corrupt"}
        return result
    if args.command == "composite-query":
        payload = {"schema": COMPOSITE_SCHEMA, "query": args.query,
                   "query_type": args.query_type}
        if not database.exists():
            return {**payload, "status": "not_built"}
        try:
            with GraphQuery(database) as query:
                result = query.composite_query(
                    args.query, query_type=args.query_type, intent=args.intent,
                    include_source=args.include_source,
                    include_callers=args.include_callers,
                    include_callees=args.include_callees,
                    include_references=args.include_references,
                    candidate_limit=args.candidate_limit,
                    context_budget=args.context_budget,
                    continuation=args.continuation)
        except ValueError as error:
            return {**payload, "status": "error",
                    "error": {"code": "invalid_input", "detail": str(error)}}
        except StaleGraphError as error:
            return {**payload, "status": "stale",
                    "error": {"code": "stale_graph", "detail": str(error),
                              "freshness": error.freshness}}
        except sqlite3.DatabaseError:
            return {**payload, "status": "corrupt"}
        return result
    try:
        with GraphQuery(database, allow_stale=args.command == "status") as query:
            if args.command == "status":
                return query.status()
            if args.command == "symbol":
                return query.find_symbol(args.name)
            if args.command == "definition":
                return query.get_definition(args.symbol)
            if args.command == "callers":
                return query.get_callers(
                    args.symbol,
                    include_ambiguous=getattr(args, "include_ambiguous", False),
                    include_test=getattr(args, "include_test", False))
            if args.command == "callees":
                return query.get_callees(args.symbol)
            if args.command == "references":
                return query.get_references(args.symbol)
            if args.command == "raw-references":
                return query.get_raw_references(
                    raw_name=args.raw_name, match=args.match,
                    file_id=args.file_id, owner_symbol_id=args.owner_symbol_id,
                    resolved_symbol_id=args.resolved_symbol_id, status=args.status,
                    limit=args.limit, max_bytes=args.max_bytes,
                )
            if args.command == "dependencies":
                return query.get_dependencies(args.shard)
            if args.command == "dependents":
                return query.get_dependents(args.shard)
            if args.command == "document":
                return query.get_document_targets(args.anchor)
            if args.command == "implemented":
                return query.get_implemented_code(args.requirement)
            if args.command == "requirements":
                return query.get_requirements(args.symbol)
            if args.command == "evidence":
                return query.get_evidence_links(status=args.status)
            if args.command == "shard":
                return {
                    "graph_generation": query.graph_generation,
                    "shard": query.storage.row(
                        "SELECT * FROM shards WHERE shard_id = ? OR path = ? LIMIT 1",
                        (args.name, args.name),
                    ),
                    "dependencies": query.get_dependencies(args.name)["data"],
                    "dependents": query.get_dependents(args.name)["data"],
                }
            if args.command == "subgraph":
                return query.get_subgraph(args.anchor, args.max_hops, args.max_nodes)
            budget = {"max_evidence": args.max_evidence, "max_symbols": args.max_symbols,
                      "max_edges": args.max_edges, "max_sections": args.max_sections}
            def configured(name: str, explicit):
                return explicit if explicit is not None else os.environ.get(name)
            bundle_options = {"max_primary": configured("PL_R2_4_MAX_PRIMARY", args.max_primary),
                              "max_supporting": configured("PL_R2_4_MAX_SUPPORTING", args.max_supporting),
                              "max_total": configured("PL_R2_4_MAX_TOTAL", args.max_total),
                              "bundle_profile": configured("PL_R2_4_BUNDLE_PROFILE", args.bundle_profile) or "generic",
                              "focus_terms": tuple(args.focus_term) or tuple(filter(None, os.environ.get("PL_R2_4_FOCUS_TERMS", "").split("\x1f")))}
            for key in ("max_primary", "max_supporting", "max_total"):
                if isinstance(bundle_options[key], str): bundle_options[key] = int(bundle_options[key])
            if args.command in {"explain-symbol", "explain_symbol"}:
                return query.explain_symbol(args.anchor, **budget, **bundle_options,
                                            analysis=args.analysis)
            if args.command in {"explain-module", "explain_module"}:
                return query.explain_module(args.anchor, **budget, **bundle_options)
            if args.command in {"find-related-code", "find_related_code"}:
                return query.find_related_code(
                    args.anchor, **budget, **bundle_options, analysis=args.analysis,
                    analysis_symbol_id=args.analysis_symbol_id)
            if args.command in {"find-related-documents", "find_related_documents"}:
                return query.find_related_documents(args.anchor, **budget, **bundle_options,
                                                    analysis=args.analysis)
            if args.command in {"trace-evidence", "trace_evidence"}:
                return query.trace_evidence(args.anchor, **budget)
    except StaleGraphError as error:
        return {"status": "failed", "error": {"code": "stale_graph", "detail": str(error), "freshness": error.freshness}}
    raise ValueError(f"unknown command: {args.command}")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    result = run(args)
    if args.command in ("context-budget", "composite-query"):
        # Delivery contract (A1 D6 / ruling A): emit exactly the canonical
        # bytes the budget accounting measured, followed by one terminal
        # newline.  The terminal newline is NOT counted in serialized_bytes.
        # No pretty-printing or outer re-expansion is allowed to inflate the
        # delivered payload; other commands keep their existing output.
        payload = canonical_serialize(result) + "\n"
        buffer = getattr(sys.stdout, "buffer", None)
        if buffer is not None:
            sys.stdout.flush()
            buffer.write(payload.encode("utf-8"))
            buffer.flush()
        else:
            sys.stdout.write(payload)
        return 0
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False))
    else:
        pprint(result, sort_dicts=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
