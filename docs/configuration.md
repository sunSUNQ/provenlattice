# Configuration

## 运行时配置面

- **数据库路径**：`index`/`update`/查询命令的 `--database`（默认 `<repo>/.provenlattice/codegraph.db`）。
- **分片策略**：`ShardStrategy`（目录分片为默认实现；切换策略经 threshold 自然触发全量写路径）。
- **分析选项**：`analyze`/`defect`/`concurrency-profile` 的 target/scope/query 参数（以各命令 `--help` 为准）。
- **java-semantic**：opt-in 的 JDT 精确语义（classpath 指纹机制内置）。

## 代码内冻结常量（不提供运行时配置）

| 常量 | 值 | 位置 | 变更 |
|---|---|---|---|
| PARSER_FACTS_VERSION | 6 | graph.py | parse-time 事实变化时 bump（Owner 决策） |
| CALL_KIND_VERSION | 4 | resolver.py | resolve-time 分类语义变化时 bump |
| LOCAL_WRITE_FALLBACK_RATIO | 0.5 | incremental.py | 安全降级阈值（=0 恒全量） |
| A1_FALLBACK_ERROR_THRESHOLD | 10 | parsing/cpp.py | 巨型 ERROR 触发 fallback 的行数阈值 |

这些常量是版本/合同的一部分：调整任一项属合同变更，须 Owner 批准。
