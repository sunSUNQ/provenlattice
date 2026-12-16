# Query API

## CLI（`provenlattice --help`，36 命令）

索引/更新：`index` / `update` / `status` / `shard` / `subgraph`
符号与关系：`symbol` / `definition` / `callers` / `callees` / `references` / `raw-references` / `dependencies` / `dependents` / `implemented`
分析：`analyze` / `analysis` / `defect` / `concurrency-profile` / `java-semantic`
证据与上下文：`evidence` / `trace-evidence` / `explain-symbol` / `explain-module` / `find-related-code` / `find-related-documents` / `task-context` / `document` / `requirements`
知识：`knowledge`
执行扩展：`execution`（显式 `--include-execution` 读取同代执行资产；读命令也可追加该开关返回附加 `execution` 块，默认关闭）

## Python（`provenlattice.query.GraphQuery`，27 个公开方法）

- 符号/定义：`find_symbol` / `get_definition` / `get_implemented_code`
- 调用关系：`get_callers` / `get_callees` / `get_call_semantics`（候选+截断语义）/ `get_references` / `get_raw_references`（有界：limit/prefix/substring/max_bytes + truncation 元数据）
- 依赖：`get_dependencies` / `get_dependents` / `get_boundary_references`
- 文档/需求：`get_document_targets` / `get_requirements`
- 证据：`get_evidence_links` / `explain_symbol` / `explain_module` / `trace_evidence` / `task_context`
- 执行扩展：`get_execution`（默认 `include_execution=False` 返回 disabled；显式开启只读同代资产，状态/三态/证据见 `docs/execution-query.md`）
- 视图：`get_subgraph` / `get_analysis_summary` / `find_related_code` / `find_related_documents` / `status`

## 1.8.0 说明

- 默认查询行为在 1.8.0 零变化（历次 PR 的默认路径零回归为验收项）。
- callers 保真度显著提升：C++ 类外成员定义体内的调用点不再以 File 为 caller。
- 证据 ID：`E-<PREFIX>-<sha256[:24]>`，前缀 CODE/DOC/CALL/REF/DEP/SHARD/XLINK/DEFECT。

## 执行扩展读取

见 [execution-query.md](execution-query.md)：CLI / GraphQuery / Fact Slice / IR / Agent-Skill 统一使用 `include_execution` 显式开关与 `execution-query-v1` 状态合同，默认 A3 响应不变。
