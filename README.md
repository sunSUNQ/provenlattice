# ProvenLattice

一个面向代码与工程知识的溯源感知知识图谱（provenance-aware code & engineering-knowledge graph）研究核心。它从真实代码仓中提取确定性的版本化关系事实，并提供符号、定义、调用关系、证据链与缺陷查询能力，供人类开发者和 Agent 消费。

> 源码版本 **1.9.0** · [简明手册](docs/releases/v1.9.0.md) · [版本说明](RELEASE_NOTES.md) · [变更记录](CHANGELOG.md)
> 详细技术文档见 [docs/index.md](docs/index.md)。

## 1. Project Overview

- **确定性事实生产**：同一输入产生字节稳定的图谱输出（CodeGraph 政策的核心红线）。
- **语法解析**：C / C++ / Java / Python 的语法级事实提取（tree-sitter）。
- **可验证的质量**：resolved/ambiguous/unresolved 三分状态（ambiguous 允许单候选降级，见 [docs/graph-data-model.md](docs/graph-data-model.md)）；无证据不猜测；未知显式 unresolved。
- **增量维护**：无变更快返、定向局部写入、版本门自动缓存升级。
- **证据消费接口**：E-CODE/E-DOC/E-CALL/E-DEP/E-XLINK/E-DEFECT 证据 ID 体系与查询接口。

## 2. What's New in 1.9.0

- **基础图谱**保留有源码依据的跨语言调用，排除仅凭同名建立的错误 `CALLS`。升级旧库后，请重新生成受影响的查询结果、切片和证据包。
- **可选执行扩展**从 C/C++ 和 Java 的执行点追踪仓库内 Python 或 Shell 脚本。构建时加 `--build-execution`，读取时加 `--include-execution`，两者默认关闭。执行证据与基础 `CALLS` 分开保存。
- **大规模建图**减少了 Resolver 处理候选和引用时的重复内存占用。实际资源需求取决于仓库规模和代码结构。

### 1.8.0 历史改进

1.8.0 聚焦「图谱事实质量修复」与「增量写路径」，共五项已落地改进：

| 项 | 内容 |
|---|---|
| E3 | C++ 类外成员函数定义（`void Foo::bar(){}`）体内的调用点正确归属成员函数，不再回退为文件级 caller |
| A1 | 预处理条件编译（`#ifdef` 等）导致的函数定义丢失自动恢复（剥离重解析 fallback，恢复事实坐标与原始源码对齐） |
| R1 | 变量/字段声明不再产生伪函数符号；声明初始化器中的调用归属声明所在作用域 |
| W1 | 增量更新内存生命周期优化（旧快照瘦身与早释放，changed 更新峰值内存下降约 29%） |
| W2 | 增量定向局部存储写入（DELETE/UPSERT）与 Generation 事务提交，附带安全降级杆与可观测字段 |

> 注意：W2 局部化的是**写路径**；增量计算路径仍为全量 build_graph（全增量计算引擎未实现，见 Roadmap）。

## 3. Core Capabilities

- **图谱构建与索引**：`index` 冷建（分片、代管理）；`update` 增量维护。
- **符号与定义**：`symbol` / `definition` 查询；声明/定义分离与重载区分。
- **调用关系**：`callers` / `callees` / `references` / `raw-references`（有界查询）。
- **分析能力**：`analyze` / `analysis` / `defect` / `concurrency-profile`（并发图谱 Profile）/ `java-semantic`（JDT 精确语义，opt-in）。
- **证据与溯源**：`evidence` / `trace-evidence` / `explain-symbol` / `task-context`。
- **知识层**：`knowledge`（独立知识层，与代码层分治）。

## 4. Architecture

```text
扫描(scanner) → 解析(parsing: tree-sitter 前端)
             → 图构建(graph: 符号/边/引用解析 resolver)
             → 存储(storage: SQLite, 分片)
             → 查询(query: 关系/证据/上下文接口)
             → 增量(incremental: 快返/缓存复用/定向写)
```

详见 [docs/architecture.md](docs/architecture.md)。

## 5. Graph Data Model

节点（nodes）：Repository / Directory / File / Namespace / Class / Struct / Function / Method / Type / Symbol。边（edges）：CONTAINS / DEFINES / CALLS / REFS / DEPENDS / boundary 跨分片边。引用（raw_references）：resolved / ambiguous / unresolved 三分 + 候选集（ambiguous 允许单候选，语义详见 [docs/graph-data-model.md](docs/graph-data-model.md)）。分片（shards）：按目录策略划分。详见 [docs/graph-data-model.md](docs/graph-data-model.md)。

## 6. Incremental Update

- **快返**：无变更时零图加载（解析缓存按源哈希复用）。
- **版本门**：`PARSER_FACTS_VERSION`（当前 6）与 `CALL_KIND_VERSION`（当前 5）双版本聚合比对；不一致自动全量重解析升级缓存，无需人工重建。
- **写路径**：changed 更新走定向 DELETE/UPSERT（`apply_local_update`）；差异集超过阈值（0.5）或异常时安全降级到全量写入。
- **正确性**：增量结果与独立全量构建逐表一致（parity 为强制验收）。

详见 [docs/incremental-update.md](docs/incremental-update.md)。

## 7. Installation

```bash
# 在 1.9.0 源码根目录，使用已激活的 Python 3.11+ 虚拟环境
python -m pip install .
python -m pip check
provenlattice --help
```

安装步骤及版本核对见[简明手册](docs/releases/v1.9.0.md)。

## 8. Quick Start

```bash
# 在同一工作目录执行，将 repo 换成待分析的源码目录
provenlattice index repo --database graph.db
provenlattice status --database graph.db --json
provenlattice update repo --database graph.db

# 可选：单独构建包含执行证据的图谱并查询
provenlattice index repo --database exec.db --build-execution
provenlattice execution repo --database exec.db --include-execution --json
```

命令与参数见 `provenlattice --help` 和各子命令的 `--help`。

## 9. Query Interface

主要接口（`provenlattice.query.GraphQuery`）：`find_symbol`、`get_definition`、`get_callers`、`get_callees`、`get_references`、`get_raw_references`（有界）、`get_call_semantics`、`explain_symbol`、`task_context`、`trace_evidence`、`get_execution` 等方法。详见 [docs/query-api.md](docs/query-api.md)。

## 10. Configuration

- 数据库路径：默认 `<repo>/.provenlattice/codegraph.db`（可显式指定）。
- 分片策略：目录分片（`ShardStrategy` 参数）。
- 分析选项：`analyze`/`defect`/`concurrency-profile` 的目标与 scope 参数（以各命令 `--help` 为准）。
- 版本常量：`PARSER_FACTS_VERSION` / `CALL_KIND_VERSION` 为代码内冻结常量，不提供运行时配置。

详见 [docs/configuration.md](docs/configuration.md)。

## 11. Performance & Reliability

- 快返：无变更 update 三仓复测 251–578ms / 1–2 MiB 峰值（较全量 -81%～-96% 时间、-99% 内存）。
- changed 更新：定向写后 aria2 实测 2.1s（该数据为单仓单机单次实验，非普遍性能保证）。
- 内存：changed 更新峰值（tracemalloc 口径）约 -29%。
- 可靠性：单事务代提交、写路径异常回滚重试、阈值降级、parity 强制验收。

所有数据均注明仓、条件与口径，详见 [docs/performance.md](docs/performance.md)。

## 12. Compatibility & Migration

- 旧调用语义的索引可能阻止普通查询。先备份，再用 `status` 检查副本并执行 `update` 升级，或从源码重新建图。
- `PARSER_FACTS_VERSION` 历史：2→3（E3）→4（A1）→5（R1）→6（A1 位置修复）。
- 回滚时配对恢复原软件和原数据库备份。详见 [1.9.0 升级步骤](docs/releases/v1.9.0.md#升级旧图谱)。

详见 [docs/migration-1.8.0.md](docs/migration-1.8.0.md)。

## 13. Known Limitations

- 文件级调用（全局初始化器 / 宏注册 / Python 模块级）保持 File 归属（语义正确，带诊断标记）。
- 增量计算路径仍为全量 build_graph；局部化仅限写路径。
- 预处理恢复采用多分支并集语义（同名分支定义按 duplicate_sites 去重、首现保留）。
- 候选证据持久化、Delta Query、全增量计算引擎、Lambda 匿名节点均未实现。

## 14. Roadmap

- **冻结**：TI-10 全增量计算引擎（FROZEN）。
- **暂缓**：TI-07 Delta Query、E1–E7 其余项、Lambda（M3）、宏调用口径（B/C）。
- **设计态**：OPT-S1 候选证据持久化（DESIGN_ONLY）。
- 未来版本的能力以 Owner 决策为准；本文件不承诺时间表。

## 历史版本能力说明（v1.6 / v1.7，保留原文）

> 下文直至第 15 节之前的版本号、分支和验证结果均为当时的历史记录。当前使用方法见 [1.9.0 简明手册](docs/releases/v1.9.0.md)。

> 以下章节为历史版本能力说明，自 1.7.0 README 原文一字不改保留。

## 三语言统一能力基线（v1.6）

v1.6.0 把 Python / C/C++ / Java 三语言收敛到同一套 L1 事实 + L2 能力契约上：

* **L1 Foundation Graph**：Python / C/C++ / Java 三语言确定性解析（Java 以 tree-sitter 语法事实接入，含 Class/Interface/Method 节点、DEFINES/CONTAINS/IMPORTS/CALLS/REFERENCES/IMPLEMENTS 边、三态引用边界）。
* **Sparse CFG/DFG 统一**：C/C++ 与 Java 复用同一套稀疏控制流 / 数据流（`sparse_cfg:java` / `sparse_dfg:java` / Field Data Flow / 同文件 interprocedural param-return），无第二套算法。
* **可选 Java 精确解析**：`java-semantic`（Eclipse JDT，独立 JVM 进程，按需启动；默认 index 永不启动 JVM）提供查询时精确绑定，fail-closed 报告 unavailable。
* **8 类 Typed Defect Query + Evidence Bundle**：`double_free` / `use_after_free` / `null_flow` / `resource_lifetime` / `lock_order` / `race_condition` / `taint_path` / `error_handling`。

> Java 能力等级为 `local-only, diagnostic`（Public Beta，未取得 RQ1 formal 资格）。

## 并发图谱事实与缺陷精度（v1.7）

v1.7.0 面向并发类漏洞检测，补齐图谱的并发语义事实、关联能力与精度护栏，让 race / lock_order / resource_lifetime / 间接调用四类并发缺陷从「能看结构」变为「能证事实」。

### 并发语义事实（事实层）

| 能力 | 事实 |
|---|---|
| 一等访问类型 | `access_kind`（READ / WRITE / READ_MODIFY_WRITE） |
| 锁集合与锁身份 | per-access `held_locks` + 锁身份关系（SAME / DIFFERENT / PROTECTS） |
| 对象身份 | canonical storage identity + query-time `DEREF_RESOLVES_TO` + must-only `same_storage` |
| 生命周期 | 生命周期序 + `is_alive_at_access`（spawn→join） |
| 间接调用 | 间接 field-callee `is_indirect` READ + query-time `MAY_CALL` |
| Scenario 归属 | `candidate.span` + `supporting_locations[]` + `scenario_annotations[]` |

### 关联与查询能力（能力层）

* 竞争访问配对：访问级 `competing_access[]` + confidence 排序 + top-K。
* 证据链：候选级 `trace_evidence[]` + `E-DEFECT` 关联，告警可溯源。
* 统一证据口径：Evidence Schema V2 五块（access / lock / competing / trace / confidence-limitation）。
* 非竞态机制暴露：additive `mechanism_facts` 块。
* 场景关联：query-time `scenario_access_relations[]`（`CONTAINS_ACCESS`）+ `function_scenario_groups[]`。

### 精度护栏（可信层）

* confidence gate：默认 `confidence_gate=0.3` 抑制低 confidence 候选；被抑制项回填 `suppressed`，可审计、可 `confidence_gate=None` 还原；冻结 FP 回归控制集（read/read、同锁、不同对象、unknown alias）。

### 明确限制（fail-closed 边界）

* 间接调用**永不**升级为 definite `CALLS`；`MAY_CALL` 仅同文件 method-local 简单赋值，跨 TU / 多目标 / unresolved 一律 `{}`。
* scenario 仅支持显式白名单 pragma（`#pragma provenlattice scenario`），普通注释 / TODO / 文本相似度不映射。
* FE-8 scenario relations 与 `MAY_CALL` 为查询期、默认 OFF、不注册 CAPABILITY。
* 候选仍为 Candidate（`resolved` ≠ Verified Finding）。

## Agent/Skill API（skill 面向接口，阶段③ + IR V2）

面向 skill 的薄接口 + 能力清单 + 消费契约（Issue #86，走法 B），以及五类并发事实的
additive 投影（Issue #87，新增 Canonical Evidence IR V2）。V1 路径只读出接口/清单/需求，
不改 skill 本体；IR V2 为**新增独立 IR**，不扩展、不改写冻结的 IR V1。

| 交付物 | 位置 | 说明 |
|---|---|---|
| Skill 薄接口 | [`src/provenlattice/evidence_projection/skill_api.py`](src/provenlattice/evidence_projection/skill_api.py) | `list_skill_capabilities()` 能力清单 + `resolve_evidence(..., ir_version="1"|"2")` 证据接口 |
| IR V2 转换器/校验 | [`src/provenlattice/evidence_projection/ir_v2.py`](src/provenlattice/evidence_projection/ir_v2.py) | 纯函数：6 Facts + 8 Relations 类型化投影 + `validate_evidence_ir_v2` |
| IR V2 输入组装器 | [`src/provenlattice/evidence_projection/ir_v2_source.py`](src/provenlattice/evidence_projection/ir_v2_source.py) | 唯一 import 引擎的模块：复用 4 个 `query_*`/`build_*` 生产入口 |
| Skill 消费契约 | [`docs/skill-interface-requirements.md`](docs/skill-interface-requirements.md) | skill 侧 13 字段映射、7 类事实现状、消费纪律、IR V2 语义限制 |

- **能力清单**（`list_skill_capabilities()`）：按 `defect_type` 组织，如实区分 `projected_facts`
  （语义事实）与 `projected_evidence`（证据/锚点位置），并如实声明 `not_projected_facts`
  （5 类 `produced_not_projected`：thread_context / parallel_feasibility / common_locks /
  spawn_join / interprocedural_path）与 `not_produced_facts`（`happens_before` + `guarded_by`，
  图谱均无对应一阶 relation）。顶层另含 `ir_versions_supported` 与 `ir_v2`（DEREF 默认关闭披露）。
- **证据接口**（`resolve_evidence(...)`）：纯 facade，`ir_version="1"`（缺省）组装
  `Registry → adapter → IR`，输出经 `validate_evidence_ir_v1` 校验通过的 Canonical Evidence IR V1；
  `ir_version="2"` 显式进入 IR V2（需 `file_path`，DEREF 默认 OFF）；未知版本 fail-closed。
  `run.projector_version` V1 恒冻结为 `NOT_APPLICABLE`，V2 为 `"2"`。
- **fail-closed**：未知 `defect_type` 透传 `UnknownDefectTypeError`；投影异常原样上抛；IR 校验失败
  抛 `EvidenceIRValidationError`，绝不返回无效 IR。
- **依赖闭环**：仅复用已交付的 Registry（#83）+ Canonical Evidence IR V1（#79）+ FactBundle v2.1
  （#78）+ IR V2（#87）；不 import skill，不读 GT/Prompt/Scorer；IR V2 输入组装器只读复用
  引擎的 `query_concurrency_context` / `query_access_lockset` / `query_call_relation` /
  `build_deref_resolution`，不重实现锁/线程/调用分析。

## Validation

| 检查项 | 结果 |
|---|---|
| 全量测试（v1.7 基线，`pytest tests`） | **853 passed, 3 subtests passed** |
| CI | test-linux / test-windows / linux-jdt-verify 三 job 全绿 |
| 集成红线回归 | 默认 index / race / lock_order / CLI-MCP envelope / 旧字段 全绿，零回退 |
| 冻结 FP 控制集 | read/read、同锁、不同对象、unknown alias 强断言 |

> 历史性能数据（1.4.0 基线，aria2 语料 1,393 文件 / 165k LOC）：默认 index 6.77s / RSS 218MB。性能数据基于特定测试语料和环境，不代表所有仓库的通用表现。

## Limitations

- 全部输出为 **Candidate**（`resolved` ≠ Verified Finding；`confidence` 为 heuristic score）
- `error_handling` 和 `taint_path` 仅 SMOKE + DIAGNOSTIC 级
- CONSUMES 仅覆盖直接传递形状（`f(malloc(n))`）
- goto 目标不建模；短路坍缩为单 BRANCH
- 无 SSA / 完整 points-to / 跨函数数据流边
- Python 缺陷检测链未验证
- Java：L1 已交付（Public Beta）；可选 JDT 精确解析已交付；record 组件、注解元素、匿名类体、隐式默认构造不提取；Java 不具备 Stable 资格，RQ1 formal 未取得
- Java Sparse CFG/DFG：跨函数数据流仅同文件短名唯一匹配；能力等级 `local-only, diagnostic`
- **v1.7 产品化边界**：GitHub Release 页 / PyPI 尚未发布（owner 决策）；完整 happens-before / 内存模型 / 完整 points-to 尚未实现；v1.7 尚未进行正式 Release Qualification
- MCP defect 查询已完成端到端客户端验证（stdio JSON-RPC 真实 server 子进程，全链路 4/4 PASS，见 `docs/v1.4-mcp-e2e-report.md`）

## Documentation

| 文档 | 说明 |
|---|---|
| [docs/capability-matrix.md](docs/capability-matrix.md) | 当前能力状态统一入口 |
| [docs/defect-query-guide.md](docs/defect-query-guide.md) | 缺陷查询使用指南 |
| [docs/roadmap.md](docs/roadmap.md) | Gold Target V2 长期路线 |
| [REPRODUCIBILITY.md](REPRODUCIBILITY.md) | 资格验证证据链 |
| [CHANGELOG.md](CHANGELOG.md) | 变更日志 |
| [docs/](docs/) | 其余设计、证据、发布与整合报告归档 |

## Research Direction

* 大规模代码结构建模
* 分层工程信息组织
* 跨层工程证据关联
* 增量图更新
* 面向 Code Agent 的结构化检索
* Graph-guided Context Retrieval
* 按需缺陷检测的 Evidence 语义

## Standalone Roadmap

```text
─── v1.6 Stable Baseline ───
Python / C/C++ / Java 三语言 L1 + Sparse CFG/DFG 统一基线          ✅ 已交付
8 类 Typed Defect Query + Evidence Bundle                          ✅ 已交付
可选 Java JDT 精确解析（diagnostic）                               ✅ 已交付

─── v1.7 Delivered（并发图谱事实 + 缺陷精度）───
access_kind / held_locks / storage identity / alias / thread ctx   ✅ 已交付
per-access lockset / race / lock scenarios                          ✅ 已交付
lifetime / DEREF / MAY_CALL                                         ✅ 已交付
Evidence Schema V2 + trace_evidence 链                              ✅ 已交付
confidence gate / top-K / suppression                               ✅ 已交付

─── Future ───
Canonical CFG / Full-Sparse 双视图收敛                             规划（Gold Target V2 Phase 3）
精确 alias / 完整 points-to / 跨函数数据流                          future candidate
完整 happens-before / 内存模型                                      future candidate
完整 Taint Analysis / sanitizer                                     future candidate
Python 缺陷检测链                                                   future candidate
Cold Store / Streaming Incremental                                  deferred (opt-in candidate)
CI / Plugin / SDK / REST                                            future candidate
```

## Status

✅ **v1.7.0 = 并发图谱事实 + 缺陷精度**（当前 tagged 版本，`main` = `9feae792`）

- 全量回归 853 passed + 3 subtests；CI 三项全绿
- 七文件图谱改进程序 R0–R11 + FE-5 / FE-8 已合入
- 上一版 v1.6.0：三语言统一能力基线（Java Sparse CFG/DFG），[provenlattice-v1.6.0](https://github.com/sunSUNQ/provenlattice/releases/tag/provenlattice-v1.6.0)
- **v1.7.0 的 GitHub Release 页与 PyPI 发布由 owner 决定，尚未发布**

详细能力矩阵见 [docs/capability-matrix.md](docs/capability-matrix.md)。

---

**ProvenLattice**

*A Software Intelligence Graph for Code Generation, Repair, and Quality Inspection*

## 15. License & Contribution

许可证以仓库 LICENSE 文件为准；贡献流程遵循 Issue-Pilot 治理（Issue → 独立实现 → 独立 Review → Owner merge）。
