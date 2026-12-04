# Performance

> 所有数据注明仓库、条件与口径；单仓单机单次实验值**不作为普遍性能保证**。

## 已记录数据

| 项 | 数据 | 仓/条件 | 口径 |
|---|---|---|---|
| 无变更快返 | 251–578ms / 1–2 MiB 峰值 | aria2/brpc/rocksdb-subset（frozen canonical 树） | #121 复测（2026-11-26），3 次中位 |
| changed 增量（W2 后） | 2.1s | aria2（单文件变更） | 开发机单次实测 |
| changed 峰值内存（W1） | -28.7%（478.0→340.7 MiB） | aria2（单文件变更） | tracemalloc 峰值 |
| 冷建 | aria2 ~6–18s（随环境波动） | aria2 | full_index wall-time |
| 有界 raw-refs | 18.7–39.9ms（limit=20）vs unbounded 1.5–21.3s | 三仓 | #121 Phase 2 口径 |
| A1 恢复率 | 96%（1,006/1,040 站点） | aria2 | E3 码重建 + fallback 覆盖判定 |

## 可靠性

- parity（增量==全量）：W1/W2 实测 True（强制验收门）。
- 写路径：单事务、异常回滚重试、阈值降级、fail-closed。
