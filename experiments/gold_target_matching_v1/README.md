# Gold 目标匹配与 canonical 归一化评价口径（M-01）

> 状态：**口径文档 V1**（2026-12-23，issue-pilot #222 / M-01）。
> 本目录为产品仓内评价口径文档；原始评测数据（`GOLD_COMMON_SCOPE.csv` /
> `GOLD_SAME_SCOPE_COMPARISON.csv` 等）为仓外历史实验资产，**仅只读引用**，不在本仓交付。

## 1. 范围与身份定义

- 评测范围：RocksDB 共同参考范围 **56 条**（frozen commit `3723420…`；CALLS 28 / IMPORTS 28）。
- 样本身份：`sample_id`（`FQV1-rocksdb-<sha8>`）+ 复合键
  `(path, start_line, raw_name, reference_type)`；EXP-007 已核验 56/56 唯一匹配。
- 四类分区**互斥**，合计 = 56：一致 28 + ABSENT 13 + PATH_LINE_CONFLICT 9 + NO_SYMBOL_ID 6。

| 分区 | 条数 | 说明 |
|---|---:|---|
| 一致（canonical 身份可用且一致） | 28 | gold symbol_id 与 V0.2 canonical 节点一致 |
| ABSENT | 13 | gold 无目标（`gold_target_status=ABSENT`） |
| PATH_LINE_CONFLICT | 9 | gold 目标与 V0.2 canonical 均存在但 path/line 不一致 |
| NO_SYMBOL_ID | 6 | gold 目标存在但无 symbol_id，无法建立 V0.2 canonical |
| **合计** | **56** | 四类互斥（无重叠行） |

逐条数据见 `gold_common_scope_partitions.csv`（本目录）。

## 2. 主指标与诊断指标

- **主评测口径 = `canonical_target_identity`**：Gold `symbol_id` → V0.2 canonical 节点，
  以 `path + start_line + kind + name` 判定命中（canonical 身份可用时）。
- **诊断口径 = `raw`（Gold 原始 `target path/start_line`）**：仅作敏感度对照
  （SENSITIVITY_NOT_PRIMARY），不作为主指标。
- **参照口径 = `archival_derived`**（symbol_id 相等 OR path 相等）：历史归档规则，
  冻结保留，仅作参照，不参与主指标判定。
- **path-only 敏感度行**：保留（SENSITIVITY_NOT_PRIMARY），用于 continuity 对照。

### 匹配优先级

1. canonical 身份（symbol_id → V0.2 canonical 节点）：最高优先级。
2. path/line 一致性：canonical 身份可用时**不否决** canonical 判定
   （PATH_LINE_CONFLICT 样本以 canonical 身份判定）。
3. 无 symbol_id（NO_SYMBOL_ID）：按 path 口径评估并标注 **UNKNOWN**。

## 3. 分类矩阵（主/诊断指标判定规则）

| 情况 | 进入主指标 | 进入诊断指标 | 分母处理 | 已有评分规则依据 | 历史结果兼容性 |
|---|---|---|---|---|---|
| canonical 身份可用且一致（28） | 是（canonical 命中判定） | 是（raw 敏感度行） | 计入 56 评估分母 | EXP-007 canonical 归一化 | 兼容（历史 0.878 同规则） |
| canonical 与 raw 路径冲突（9） | 是（canonical 身份判定，raw 冲突不否决） | 是（raw/path-only 敏感度行） | 计入 56 评估分母 | EXP-007 canonical + SENSITIVITY_NOT_PRIMARY | 兼容 |
| 无 symbol_id（6） | **UNRESOLVED_CONTRACT**（计分方式待独立评审确认） | 是（path 口径 + UNKNOWN；raw 不计为命中） | **UNRESOLVED_CONTRACT**（是否计入 56 分母待确认） | 无逐条计分先例 | **UNRESOLVED_CONTRACT** |
| 复合键无法唯一映射 | 合同规则：不作猜测性命中，计入不可映射披露 | 是（披露行） | 按 EXP-007 复合键 56/56 唯一匹配，当前 0 实例 | EXP-007 复合键核验 | 兼容（0 实例） |
| ABSENT（13） | 是（JUSTIFIED_ABSTENTION 计入 TN 分母） | 是 | 计入 56 分母（TN 分母） | EXP-007 排除规则 | 兼容（历史/当前一致） |

> **不得因为本次格式统一而改变历史评分规则**；现有证据无法确定的计分方式标
> **UNRESOLVED_CONTRACT**，禁止自行创造评分规则。上表 UNRESOLVED_CONTRACT 项须经
> 独立评审（持有 Gold 与评分器维护权属方）确认后方可定案。

## 4. 注册表计数修订（P006/P014，10 → 15）

- 原注册表 P006/P014 记录"10 个 target 条目"（EXP-007 按首条 target 统计的
  9 False + 1 条 DIVERGENT 首条无 symbol_id）。
- REG-002-A 逐行复核（56 条全量）：gold 目标 path 非空且与 V0.2 canonical 不一致的
  行为 **15 条** = PATH_LINE_CONFLICT 9 + NO_SYMBOL_ID 6。
- **计数修订为 15 条**，并标注分类：
  - PATH_LINE_CONFLICT 9：`f66d19a8` `85a27eca` `b0706586` `80423715` `e23ab7de`
    `30396f25` `57225295` `b969dd7c` `ec85e572`；
  - NO_SYMBOL_ID 6：`657008a8` `ec017de0` `ecb7a689` `8b4ca63d`（UNIQUE）、
    `7c9c1169` `3b90b893`（DIVERGENT）。
- 该计数差异（10 vs 15）源于 NO_SYMBOL_ID 类样本在 EXP-007 首条 target 计数中
  未被计入；本口径文档以 15 条为准，并在第 3 节将 NO_SYMBOL_ID 标为
  UNRESOLVED_CONTRACT。

## 5. 历史与当前结果对照（既有观测，保留）

| 口径 | 版本 | TP | FN | F1 | 状态 |
|---|---:|---:|---:|---:|---|
| canonical（主） | historical V0.2 | 36 | 7 | 0.878049 | MEASURED |
| canonical（主） | current 1.9.0 | 32 | 11 | 0.820513 | MEASURED |
| raw（诊断） | current 1.9.0 | 27 | 16 | 0.692308 | PARTIAL / SENSITIVITY_NOT_PRIMARY |
| path-only（敏感度） | current 1.9.0 | 29 | 14 | 0.74359 | PARTIAL / SENSITIVITY_NOT_PRIMARY |

- 历史与当前 canonical 差异的**原因与责任归属待独立评审**，不得提前认定产品退化
  或评分规则问题。
- 差异集中在 CALLS；IMPORTS 各口径均为 1.0（20/20）。

## 6. P013 关联标注（仅标注，不归因）

- 重叠条目（仅标注 overlap，禁止提前归因/定性）：`30396f25…`、`b0706586…`、
  `f66d19a8…` 三条 CALLS historical resolved → current unresolved/ambiguous；
  独立条目 `db52da45…` CALLS historical resolved → current unresolved。
- P013 专项不在本 Issue 范围。

## 7. 资产归属

- **产品仓内评测文档（本目录，可交付）**：本口径文档、`gold_common_scope_partitions.csv`、
  注册表 P006/P014 计数说明（第 4 节）。
- **仓外历史实验资产（仅只读证据，不可交付/不可修改）**：开发机评测目录的
  `GOLD_COMMON_SCOPE.csv` / `GOLD_SAME_SCOPE_COMPARISON.csv` / EXP-007 实验记录等。
- **禁止修改**：原始 Gold 文件、评分器、历史评测数据、历史评分结果。

## 8. 约束

- 禁止修改 Gold、评分器及历史实验资产；禁止重写历史评分结果（0.878 不失效）。
- 禁止利用被评测工具预测结果反向选择 Gold 映射。
- 禁止自行创造评分规则（UNRESOLVED_CONTRACT 项须独立评审定案）。
- 禁止将 raw 口径重新定义为主口径。
- 三种既有口径（canonical / archival / raw）与 path-only 敏感度行完整保留。
