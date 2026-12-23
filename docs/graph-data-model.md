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

- **resolved**：已确定绑定（resolved_symbol_id 非空）。
- **ambiguous**：存在候选但未确定绑定（candidate_symbols 保留，不绑定）；**允许单候选**。
- **unresolved**：无保留候选且未确定绑定（不猜测）。

### 候选数量与绑定确定性

候选数量描述"可能性集合大小"，绑定确定性描述"是否已确定绑定"；二者独立，**单候选 ≠ 确定绑定**。`ambiguous` 的判定条件是"有候选但未选中"，而非"候选数 >= 2"（`resolver.py` 三态判定：`resolved if selected else (ambiguous if candidate_ids else unresolved)`）。

### 单候选 ambiguous 的现有实现路径

1. **语言不兼容降级**：CALLS 语言/链接过滤后剩余 1 个兼容候选仍标 ambiguous（`language_incompatible_demotion`）。
2. **同文件解析 + receiver 类型未知**：同文件候选存在但 receiver 类型未知时保留候选、永不绑定（P2-A R1）。
3. **全局阶梯 receiver 类型未知**：全局候选存在但 receiver 类型未知时保留候选、返回 ambiguous。
4. **同文件候选集剔除 source 自身**：同文件候选集中剔除调用点自身符号后剩余 1 个候选，仍保持 ambiguous（非降级）。

上述路径由 `resolver.py` 实现并被现有测试明确断言为有意行为；单候选 ambiguous 记录不是错误边或产品缺陷。

### 三类概念的区分

- **解析状态**：resolved / ambiguous / unresolved 三态（上述定义）。
- **候选关系**：`candidate_symbols` 与候选来源（同文件、全局、导入、语言过滤等）。
- **确定关系**：`resolved_symbol_id` 唯一绑定（仅 resolved 状态持有）。

## 1.8.0 相关语义

- 文件级调用 = File-owned（A2 语义合同）：owner 为 File 节点 + `owner_fallback` 诊断标记，属合法类别。
- 恢复符号（A1）：metadata 含 `a1_recovered`；分支变体按 `duplicate_sites` 去重。
- 变量声明（R1）：不再产出 Function/Method 符号。
