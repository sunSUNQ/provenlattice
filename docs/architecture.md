# Architecture

## 分层

```text
scanner       扫描仓库（语言识别、源哈希、路径）
parsing       tree-sitter 前端（cpp/c/java/python 提取器）
graph         图构建：符号节点、DEFINES 边、引用解析（resolver）、分片
storage       SQLite 持久化：nodes/edges/shard_edges/raw_references/files/file_state/shards/graph_generation
incremental   增量更新：快返、解析缓存复用、双版本门、定向写
query         查询层：符号/定义/调用关系/证据/任务上下文
knowledge     独立知识层（与代码层分治，knowledge 边不参与代码层写路径）
```

## 关键机制

- **符号身份**：`symbol_id = f(repo, path, kind, qualified_name, signature)` —— 确定性、无位置组分。
- **引用解析**：resolver 按 qualified_name 建表，三级状态 resolved / ambiguous / unresolved；候选集保留；File 回退写诊断字段 `owner_fallback`/`intended_source`（E3 M1-b）。
- **分片**：目录分片策略；跨分片边界边（scope=boundary）进 shard_edges 表。
- **代管理**：`graph_generation` 行 + `repositories.current_generation` 指针；行代 = last-write 簿记，可见性只认当前代指针。
- **双版本门**：`PARSER_FACTS_VERSION`（parse-time 事实契约）与 `CALL_KIND_VERSION`（resolve-time 分类语义）聚合比对，驱动缓存自动升级。

## 1.8.0 变更面

- `parsing/cpp.py`：E3 显式段压栈、A1 fallback、A1-loc 字节保留剥离、R1 声明快路径。
- `incremental.py`：W1 快照瘦身/早释、W2 差异集构造 + 写路径切换 + 降级杆 + 可观测字段。
- `storage.py`：W2 定向写原语 + `apply_local_update`（+W1 只读查询）。
- `graph.py`：版本常量（当前 PARSER_FACTS_VERSION=6）。
