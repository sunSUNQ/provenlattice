# Changelog

所有已发布里程碑按时间倒序记录。tag 命名遵循 `provenlattice-*` 前缀约定；
各阶段的"已完成 / 明确未包含"以对应发布文档为准（`docs/releases/`）。

## ProvenLattice 1.8.0 — 图谱质量修复与增量写路径（建议发布日期：待定）

### — A1 位置修复：恢复事实坐标与原始源码对齐（issue-pilot#171）

- `parsing/cpp.py`：M2 fallback 的预处理剥离改为**字节保留置空**（指令行与续行内容替换为等长空格，保留 CRLF/UTF-8 字节坐标与换行结构）——恢复符号与调用点引用现在携带原始源码的行号与字节区间。
- `graph.py`：`PARSER_FACTS_VERSION` 5→6（位置字段属持久化解析事实）。

### 增量定向写与内存优化（issue-pilot#164 / #165）

- 增量 changed 更新改用定向写入（局部 DELETE/UPSERT），不再整表重写；差异集超过阈值自动回退全量写入，异常自动回滚重试、仍失败 fail-closed（安全回退机制，`LOCAL_WRITE_FALLBACK_RATIO`）。
- Generation 语义：Row Generation = last-write 簿记；图谱可见性唯一依据 Graph Generation（原子提交保持单事务）。
- 增量内存优化：旧快照瘦身与早释放，changed 更新峰值内存下降约 29%。
- 增量可观测性：update 返回信封新增执行模式 / 写入模式 / 回退原因 / 分阶段耗时 / 峰值 RSS。

### R1：C/C++ declaration 分支伪符号与初始化器归属修复（issue-pilot#167）

- `parsing/cpp.py`：变量/字段声明不再产出 Function/Method 符号、不再压入 scope；初始化器调用在声明所在作用域内 walk（文件级 → File-owned 语义，函数内 → 归属外层函数）；函数原型（declaration 含 function_declarator）与函数指针声明（保留 callable 跟踪）语义不变。
- `graph.py`：`PARSER_FACTS_VERSION` 4→5（伪符号移除属 parse-time 事实变化）。

### A1：C/C++ 预处理断链恢复（issue-pilot#166）

- `parsing/cpp.py`：M2 fallback——主解析含巨型 ERROR 节点（跨度 > `A1_FALLBACK_ERROR_THRESHOLD`=10 行）时，剥离 `#` 指令行（保留全部分支文本）重解析，按 (kind, qualified_name, signature) 三元组 additive 恢复被吞的函数符号（`a1_recovered` 标记 + `duplicate_sites` 分支去重），并恢复其体内 CALLS/imports 的 owner 归属；fallback 失败安全回退主解析结果。
- `graph.py`：`PARSER_FACTS_VERSION` 3→4（parse-time 事实变化；增量走既有 cache-upgrade 自动全量重解析）。

### E3：C++ 类外成员定义 owner 对齐（issue-pilot#156）

- `parsing/cpp.py`：类外成员定义（`void Foo::bar(){}`）体内调用点的
  `source_qualified_name` 从短名（`bar`）对齐为定义节点 qualified_name
  （`Foo.bar`），CALLS caller 不再解析失败回退 File 节点。
- `resolver.py`：File 回退路径 additive 诊断 metadata
  （`owner_fallback="file"` + `intended_source`）；只记录，不参与解析选择、
  候选阶梯或缓存复用判定。
- `PARSER_FACTS_VERSION` 2→3（parse-time 事实契约版本）：首次
  `incremental_update` 自动走 cache-upgrade 全量重解析，无需人工全量重建；
  `CALL_KIND_VERSION` 不动（resolve-time 分类语义未变）。
- **预期 ID 变化**：owner=File 的 C++ 引用 `raw_reference_id` 与 CALLS
  `edge_id`（source.id 由 File 节点变为真实函数节点）随之变化；symbol_id、
  callee 侧 edge_id、nodes 行数不变。规模口径见 issue-pilot#156 B5-5。
- **回滚**：revert 本 PR 并回退 `PARSER_FACTS_VERSION`（回退部署须保证版本号
  与缓存版本一致，见增量快路径门 `_parser_facts_current`）；随后全量重建
  索引即与回退前语义一致。

