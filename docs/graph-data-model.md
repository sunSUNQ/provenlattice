# Graph Data Model

## 表（SQLite，无外键强制）

| 表 | 键 | 内容 |
|---|---|---|
| repositories | repo_id | 仓元数据 + current_generation |
| files | file_id | 文件行（path/source_hash/shard） |
| file_state | file_id | 文件状态（增量检测用） |
| nodes | id | 节点（kind/qualified_name/start_line/end_line/signature/metadata） |
| edges | id | 边（src/dst/type/provenance/confidence/generation/metadata） |
| shard_edges | id | 跨分片 boundary 边 |
| raw_references | id | 引用行（owner_symbol_id/raw_name/status/candidates/resolved_symbol_id/…） |
| shards | shard_id | 分片（nodes_count/edges_count/api_fingerprint/boundary_dirty） |
| graph_generation | repo_id+generation | 代记录（mode/metrics） |

## 节点与边类型

- 节点 kind：Repository / Directory / File / Namespace / Class / Struct / Interface / Function / Method / Type。
- 边 type：CONTAINS（文件系统）/ DEFINES（文件→符号）/ CALLS（调用）/ 引用类（REFS/DEPENDS 等，按语言与关系）/ boundary 跨分片边。

## 引用三态

- **resolved**：唯一确定绑定（resolved_symbol_id）。
- **ambiguous**：多候选（candidate_symbols 保留，不绑定）。
- **unresolved**：无候选（不猜测）。

## 1.8.0 相关语义

- 文件级调用 = File-owned（A2 语义合同）：owner 为 File 节点 + `owner_fallback` 诊断标记，属合法类别。
- 恢复符号（A1）：metadata 含 `a1_recovered`；分支变体按 `duplicate_sites` 去重。
- 变量声明（R1）：不再产出 Function/Method 符号。
