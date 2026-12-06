# Incremental Update

## 完整流程

```text
scan_repository（全量扫描，源哈希）
  → changed = added ∪ modified ∪ deleted（source_hash 对比；rename=delete+add）
  → 双版本门（_parser_facts_current：File 元数据中 parser_facts_version + call_kind_version）
       ├─ 全部一致且无 changed → 快返（零图加载；quick_index_ok 完整性门）
       └─ 版本不一致 → stale_parser = 缓存版本≠当前版本的文件全集 → 全部重解析
  → 解析：changed ∪ stale 重解析；其余复用解析缓存（parsed_from_dict）
  → build_graph：全语料图构建（计算路径未局部化）
  → 差异集：nodes added/removed/updated、edges added/removed、shards updated、引用重写集
  → 写路径选择：
       write_ratio ≤ LOCAL_WRITE_FALLBACK_RATIO(0.5) → apply_local_update（定向 DELETE/UPSERT）
       超阈值 → replace_snapshot（全量）
       apply_local_update 异常 → 事务回滚 → replace_snapshot 重试 → 仍失败抛错（fail-closed）
  → graph_generation 行 + 单事务提交 → metrics/Delta 返回
```

## Generation 语义

- 单事务代提交：提交前失败整体回滚，旧代完整。
- Row Generation = last-write 簿记；**图谱可见性唯一依据 = Graph Generation**（current_generation 指针），查询不得用行代过滤可见性。
- 多代并存/旧代回收：未实现（OUT_OF_SCOPE）。

## 安全降级（Safety Switch）

- `LOCAL_WRITE_FALLBACK_RATIO`（incremental.py 模块级常量，当前 0.5）：差异集规模/现有行数（逐表取最大）超过阈值 → 全量写入。
- 阈值 = 0 → 恒全量（永久降级杆）；调整阈值属合同变更（Owner 批准）。

## 可观测性

- 返回信封：`execution_mode` / `write_mode` / `fallback_reason` / 分阶段耗时 / 峰值 RSS。
- metrics：files_parsed/reused、references_reprocessed/reused、shards_updated/reused、impact_frontier 等。

## 正确性

- parity（增量 == 独立全量，逐表 id 集合）为强制验收；W2 实测 aria2 parity=True。

## 1.8.0 变更

- W1：旧快照 id 集合 + 按需取行（O1）、新图 dict 早释（O2）、unchanged 解析事实早释（O3）。
- W2：定向写路径 + 降级杆 + Generation 簿记 + 可观测字段。
