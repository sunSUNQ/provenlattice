# Gold 目标匹配与 canonical 归一化评价口径（M-01）

> 状态：**口径文档 V2**（2026-12-23，issue-pilot #224 / REG-002-D1 修订；源 Issue #222 / PR #180）。
> 本目录为产品仓内评价口径文档；原始评测数据（`GOLD_COMMON_SCOPE.csv` /
> `GOLD_SAME_SCOPE_COMPARISON.csv` 等）为仓外历史实验资产，**仅只读引用**，不在本仓交付。

## 1. 范围与样本身份

- 评测范围：RocksDB 共同参考范围 **56 条**（frozen commit `3723420…`；CALLS 28 / IMPORTS 28）。
- **完整样本身份**：`gold_common_scope_partitions.csv` 使用完整 `sample_id`，格式为
  `FQV1-rocksdb-<16 位十六进制后缀>`（如 `FQV1-rocksdb-657008a8ca392740`）。
- **简称规则**：本报告及正文允许使用唯一的 8 位后缀前缀作为简称（如 `657008a8`），
  但简称**不替代完整样本身份**；逐条引用以 CSV 完整 `sample_id` 为准。
- 复合键 `(path, start_line, raw_name, reference_type)`；EXP-007 已核验 56/56 唯一匹配。
- 四类分区**互斥**，合计 = 56：一致 28 + ABSENT 13 + PATH_LINE_CONFLICT 9 + NO_SYMBOL_ID 6。

| 分区 | 条数 | 说明 |
|---|---:|---|
| 一致（canonical 身份可用且一致） | 28 | gold symbol_id 与 V0.2 canonical 节点一致 |
| ABSENT | 13 | gold 无目标（`gold_target_status=ABSENT`） |
| PATH_LINE_CONFLICT | 9 | 可获得 canonical 身份，但路径或行号冲突 |
| NO_SYMBOL_ID | 6 | 无法通过 symbol_id 建立 V0.2 canonical 身份 |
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
3. 无 symbol_id（NO_SYMBOL_ID）：无法建立 canonical 身份，按 path 口径评估并标注
   **UNKNOWN**；当前 canonical 计分事实见 §3（已恢复，非 UNRESOLVED_CONTRACT）。

### 证据等级约定

本目录所有逐条计分按证据等级标注（不得混用）：

- **DIRECT**：冻结状态列直接可读（如 `GOLD_COMMON_SCOPE.csv` 的
  `current_canonical_state` / `historical_system_status` 列）。
- **RECONSTRUCTED**：由冻结证据 + 文档化规则确定性恢复（算术闭合可验证）。
- **INFERRED**：有依据的推断，无逐条冻结证据。
- **UNRESOLVED**：原始证据缺失，无法确定。

## 3. 分类矩阵（主/诊断指标判定规则）

| 情况 | 进入主指标 | 进入诊断指标 | 分母处理 | 已有评分规则依据 | 历史结果兼容性 |
|---|---|---|---|---|---|
| canonical 身份可用且一致（28） | 是（canonical 命中判定） | 是（raw 敏感度行） | 纳入 56 条共同参考记录 | EXP-007 canonical 归一化 | 兼容（历史 0.878 同规则） |
| canonical 与 raw 路径冲突（9） | 是（canonical 身份判定，raw 冲突不否决） | 是（raw/path-only 敏感度行） | 纳入 56 条共同参考记录 | EXP-007 canonical + SENSITIVITY_NOT_PRIMARY | 兼容 |
| 无 symbol_id（6） | 是（current canonical 计分已恢复：**1 TP / 1 FP / 5 FN**，RECONSTRUCTED） | 是（path 口径 + UNKNOWN；raw 计分 **0 TP / 2 FP / 6 FN**，RECONSTRUCTED） | 六条全部进入 Recall 正例分母（43） | REG-002-C2 恢复 + EXP-006:129 通用规则 | 当前 RESOLVED；**历史逐条计分仍为证据缺口（UNRESOLVED）** |
| 复合键无法唯一映射 | 合同规则：不作猜测性命中，计入不可映射披露 | 是（披露行） | 按 EXP-007 复合键 56/56 唯一匹配，当前 0 实例 | EXP-007 复合键核验 | 兼容（0 实例） |
| ABSENT（13） | 是（**11 条 JUSTIFIED_ABSTENTION → TN；2 条 FALSE_RESOLUTION_ON_ABSENT → FP**，DIRECT） | 是 | TN 仅参与 56 条共同参考记录的样本统计，**不进入 Precision、Recall 与 F1 计算**（不进入 Recall 正例分母）；2 FP 计入 Precision 分母 | EXP-007 排除规则 | 兼容（历史/当前一致） |

ABSENT 的 2 条 FP（FALSE_RESOLUTION_ON_ABSENT，均 CALLS / unique_symbol_resolution）：
`FQV1-rocksdb-8e526ba5ac0d956a`（`8e526ba5`）、`FQV1-rocksdb-aa505d4616aede0b`（`aa505d46`）；
其余 11 条 ABSENT 均为 JUSTIFIED_ABSTENTION → TN（CALLS/IMPORTS 混合，见
`gold_common_scope_partitions.csv`）。ABSENT **不进入 Recall 正例分母**（43 不含 ABSENT）。

> **不得因为本次格式统一而改变历史评分规则**；现有证据无法确定的计分方式标
> **UNRESOLVED_CONTRACT**，禁止自行创造评分规则。NO_SYMBOL_ID 六条 current
> canonical 计分已由 REG-002-C2 从冻结状态列（DIRECT）+ 文档化规则确定性恢复
> （RECONSTRUCTED）定为 **1 TP / 1 FP / 5 FN**（全部进入 Recall 正例分母 43）；
> 仅此六条 current 计分事实更新为 RESOLVED。**历史逐条评分事实**（历史 scorer
> 脚本缺失，仅冻结状态列）与 **174 条全量范围逐条 ledger**（缺失）仍标注证据缺口，
> 不得声称已完整恢复。

### NO_SYMBOL_ID 六条 current canonical 计分（RECONSTRUCTED）

| 样本（完整 sample_id） | 简称 | gold_target_status | current canonical 计分 | 说明 |
|---|---|---|---|---|
| `FQV1-rocksdb-657008a8ca392740` | `657008a8` | UNIQUE | FN | unresolved（MISSED_RESOLUTION_OPPORTUNITY） |
| `FQV1-rocksdb-ec017de0157014f4` | `ec017de0` | UNIQUE | FN | unresolved（MISSED_RESOLUTION_OPPORTUNITY） |
| `FQV1-rocksdb-ecb7a6891b617490` | `ecb7a689` | UNIQUE | **FP + FN** | resolved 但 WRONG_TARGET_RESOLUTION（正确目标未命中，同时贡献 FP 与 FN） |
| `FQV1-rocksdb-8b4ca63de7918ec9` | `8b4ca63d` | UNIQUE | FN | ambiguous（MISSED_RESOLUTION_OPPORTUNITY） |
| `FQV1-rocksdb-7c9c116938584ddb` | `7c9c1169` | DIVERGENT | **TP** | resolved（CORRECT_RESOLUTION） |
| `FQV1-rocksdb-3b90b89381b8d13d` | `3b90b893` | DIVERGENT | FN | unresolved（MISSED_RESOLUTION_OPPORTUNITY） |

合计：**1 TP / 1 FP / 5 FN**；六条全部进入 Recall 正例分母（43）。
- `ecb7a689` 同时贡献 FP 与 FN 的原因：关系级口径"正确目标未命中"
  （EXP-006 FINAL_SUMMARY.md:129），即解析到了错误目标（FP）且正确目标未命中（FN）。

### NO_SYMBOL_ID 六条 raw（诊断口径）逐条计分（DIRECT + RECONSTRUCTED）

| 样本（完整 sample_id） | 简称 | raw 状态（冻结列 DIRECT） | raw 计分 | 说明 |
|---|---|---|---|---|
| `FQV1-rocksdb-657008a8ca392740` | `657008a8` | unresolved（`current_raw_path_line_state`=MISSED_RESOLUTION_OPPORTUNITY） | FN | 正确目标未命中 |
| `FQV1-rocksdb-ec017de0157014f4` | `ec017de0` | unresolved（MISSED_RESOLUTION_OPPORTUNITY） | FN | 正确目标未命中 |
| `FQV1-rocksdb-ecb7a6891b617490` | `ecb7a689` | resolved（WRONG_TARGET_RESOLUTION） | **FP + FN** | 解析到错误目标（FP）且正确目标未命中（FN） |
| `FQV1-rocksdb-8b4ca63de7918ec9` | `8b4ca63d` | ambiguous（MISSED_RESOLUTION_OPPORTUNITY） | FN | 正确目标未命中 |
| `FQV1-rocksdb-7c9c116938584ddb` | `7c9c1169` | resolved（WRONG_TARGET_RESOLUTION） | **FP + FN** | 解析到错误目标（FP）且正确目标未命中（FN） |
| `FQV1-rocksdb-3b90b89381b8d13d` | `3b90b893` | unresolved（MISSED_RESOLUTION_OPPORTUNITY） | FN | 正确目标未命中 |

合计：**0 TP / 2 FP / 6 FN**。
- 逐条 raw 状态取自 `GOLD_COMMON_SCOPE.csv` 冻结状态列 `current_raw_path_line_state`（**DIRECT**）；raw 计分由关系级口径规则（EXP-006:129）确定性恢复（**RECONSTRUCTED**）。
- **逐条直接引用冻结状态列，非由合计反推**。
- 注意：`7c9c1169` 在 raw 口径下为 WRONG_TARGET_RESOLUTION（FP + FN），在 canonical 口径下为 CORRECT_RESOLUTION（TP）——两口径计分不同，属预期（raw 为敏感度诊断口径，不作主指标）。

### 计分事实的区分（不得混用）

- **当前共同范围已恢复的计分事实**（六条，RESOLVED；依据冻结状态列 DIRECT + 规则确定性恢复 RECONSTRUCTED）。
- **历史逐条评分事实**（历史 scorer 脚本 `system-gold-join-v1` 缺失，仅有冻结状态列；
  不得声称历史评分实现已完整恢复）。
- **对未来样本适用的通用评分规则**（EXP-006:129 定义，仍适用）。
- **尚未取得原始证据的部分**（174 条全量逐条 ledger 缺失，见 §9 历史资产缺口）。

## 4. 注册表计数修订（P006/P014，10 → 15）

- 原注册表 P006/P014 记录"10 个 target 条目"（EXP-007 按首条 target 统计的
  9 False + 1 条 DIVERGENT 首条无 symbol_id）。
- REG-002-A 逐行复核（56 条全量）：gold 目标存在但无法与 V0.2 canonical 一致匹配的
  行为 **15 条** = PATH_LINE_CONFLICT 9 + NO_SYMBOL_ID 6。
- **计数修订为 15 条**，并标注分类（两类性质不同，不得混为一谈）：
  - **PATH_LINE_CONFLICT 9（路径/行号冲突，canonical 身份可获得）**：`f66d19a8`
    `85a27eca` `b0706586` `80423715` `e23ab7de` `30396f25` `57225295` `b969dd7c`
    `ec85e572`；
  - **NO_SYMBOL_ID 6（身份缺失，无法通过 symbol_id 建立 V0.2 canonical 身份，
    不是路径冲突）**：`657008a8` `ec017de0` `ecb7a689` `8b4ca63d`（UNIQUE）、
    `7c9c1169` `3b90b893`（DIVERGENT）。
- **15 条为映射相关异常总量（9 + 6）**；不得将六条身份缺失的记录全部描述为
  "已证明存在 canonical 路径冲突"（身份缺失 ≠ 路径冲突）。
- 该计数差异（10 vs 15）源于 NO_SYMBOL_ID 类样本在 EXP-007 首条 target 计数中
  未被计入；本口径文档以 15 条为准，六条 NO_SYMBOL_ID 的 current canonical 计分
  已在 §3 恢复为 RESOLVED（1 TP / 1 FP / 5 FN），历史逐条计分仍为证据缺口。

## 5. 历史与当前结果对照（既有观测，保留）

56 = 共同参考记录总数（CALLS 28 / IMPORTS 28；evaluable 56）。正例总数 = TP + FN
（43，含六条 NO_SYMBOL_ID 全部进入 Recall 正例分母）；实际预测正例数 = TP + FP。
**TN 不进入 Precision、Recall 与 F1 的计算**（TN 仅参与 56 条共同参考记录的样本统计）。
F1 计算式：**2TP / (2TP + FP + FN)**。

| 口径 | 版本 | TP | FP | FN | Precision（TP/(TP+FP)） | Recall（TP/(TP+FN)） | F1 | 状态 |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| canonical（主） | historical V0.2 | 36 | 3 | 7 | 36/39 | 36/43 | 0.878049 | MEASURED |
| canonical（主） | current 1.9.0 | 32 | 3 | 11 | 32/35 | 32/43 | 0.820513 | MEASURED |
| raw（诊断） | current 1.9.0 | 27 | 8 | 16 | 27/35 | 27/43 | 0.692308 | PARTIAL / SENSITIVITY_NOT_PRIMARY |
| path-only（敏感度） | current 1.9.0 | 29 | 6 | 14 | 29/35 | 29/43 | 0.74359 | PARTIAL / SENSITIVITY_NOT_PRIMARY |

- Precision 分母（TP+FP）：historical canonical 39、current canonical 35、current raw 35、path-only 35；Recall 分母（TP+FN）：四口径均为 43。列内容为 TP/分母 的指标表达，与列名一致。
- 数据来源与恢复方式：TP/FP/FN 冻结总数取自 `GOLD_SAME_SCOPE_COMPARISON.csv`
  （DIRECT）；逐行算术闭合（TP+FP / TP+FN / F1 计算式）为 RECONSTRUCTED。
- 保持原始历史指标不变（0.878 / 0.821 / 0.692 为既有观测，不设为强制目标）。
- 历史与当前 canonical 差异的**原因与责任归属待独立评审**，不得提前认定产品退化
  或评分规则问题。
- 差异集中在 CALLS；IMPORTS 各口径均为 1.0（20/20）。

## 6. P013 关联标注（仅标注，不归因）

- 重叠条目（仅标注 overlap，禁止提前归因/定性；完整 `sample_id` 见
  `gold_common_scope_partitions.csv` 的 `p013_overlap=True` 行）：
  - `FQV1-rocksdb-30396f25c69c979a`（`30396f25`）、
    `FQV1-rocksdb-b070658664f8eb34`（`b0706586`）、
    `FQV1-rocksdb-f66d19a80d90cc4d`（`f66d19a8`）——三条 CALLS
    historical resolved → current unresolved/ambiguous；
  - 独立条目 `FQV1-rocksdb-db52da4576e9fbc6`（`db52da45`）——CALLS
    historical resolved → current unresolved。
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

## 9. 历史资产缺口（登记，不创建额外任务）

- **历史 scorer 脚本（`system-gold-join-v1`）缺失**：影响 174 条全量范围的实现级复核；
  56 条共同范围不受影响（冻结状态列 DIRECT 可读）。
- **174 条全量逐条 TP/FP/FN/TN ledger 缺失**：影响全量范围逐条归属；56 条共同范围
  的逐条计分由冻结状态列 + 文档化规则确定性恢复（RECONSTRUCTED）闭合。
- 本目录仅登记缺口及影响范围，不创建额外产品开发任务、不开展恢复实验。
