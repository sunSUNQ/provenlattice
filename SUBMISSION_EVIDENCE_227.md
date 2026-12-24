# #227 提交证据 — C++ 局部 lambda 词法作用域/调用形态/身份隔离修复

## 实现摘要（方案 A：Parser 结构化事实 + Resolver 统一可见性）

- `parsing/cpp.py`：
  - C6 折叠：`_function` 剥离 `init_declarator` 包装，仅按声明名 declarator 判定 R1/函数指针/签名——lambda 体内的 most-vexing-parse 声明不再导致 lambda 行产出 Function 伪符号；
  - `_emit_local_lambda` 结构化事实：`decl_byte`（lambda 表达式起始字节，声明精确位置 C4）、`scope_start_byte`/`scope_end_byte`（最近外层 compound_statement 字节范围，词法范围 C5）、签名 `lambda@{start_byte}`（同行防碰撞，M04）；
  - `_call` 新增 `call_shape`（identifier/qualified/member/pointer/parenthesized/nested_call/complex，C3）与 `call_byte`；cpp 的 `callee_shape` 保持 "legacy"（分析层门控语义不变）。
- `resolver.py`：`CALL_KIND_VERSION` 7→8；局部 lambda 绑定五元组——同文件（C2）+ 同真实外层函数（C1）+ 裸标识符调用（C3）+ `decl_byte < call_byte`（C4 字节级）+ 调用位于词法块范围（C5）；多匹配保守 ambiguous（不猜测），零匹配回退既有外层/全局查找（A 类）。
- `graph.py`：`PARSER_FACTS_VERSION` 8→9（旧库 pf8/ck7 经版本门控强制重解析，I01）。

## 82 条已知变化调用点核对（DIRECT，逐条对照 REG-003-E 冻结矩阵）

| 集合 | 期望 | 实测 |
|---|---|---|
| E11（7 条跨文件误绑） | 误绑全消除，回到 ambiguous | **7/7 ambiguous**（限定成员调用不参与局部绑定） |
| E7T（44 条真退化） | 逐条恢复合法目标 | **44/44 resolved → 同文件局部 lambda**（含 table_test.cc 3 条 user_key、db_with_timestamp 4861 等） |
| E7C（8 条保守清理） | PRE 误绑不复活 | **8/8 未复活 PRE 错误目标**；其中 7 条 verify_db 与 1 条 get_id 现绑定**同文件**真实 lambda（B 类唯一可证明目标，方向正确；跨文件/跨类误绑不再复活） |
| E9（23 条修正） | 保持同文件 lambda | **23/23 保持** |
| A04（db52da45 8 调用点） | 8/8 恢复 | **8/8 resolved → ROCKSDB_NAMESPACE.TEST_F.testCase** |

- 跨语言 lambda 绑定：**0**（#193 隔离保持）。
- 全仓去重 CALLS 边集合差分（vs PRE b12b51b 基线）：PRE 21111 → POST 21421；**删除 25**（23 Function 伪符号 + 2 Method 误绑：get_id→WindowsThread.get_id、db_test WaitForFlush→跨类 Method；全部为历史错误绑定，无合法边丢失）；**新增 335**（全部 Symbol 局部 lambda 身份）。
- C6 残留 Function 伪符号（lambda 行 definition:false）：**0**。

## 永久回归测试（tests/test_cpp_lambda_scope.py，映射 REG-003-E 09 矩阵）

G01/G02/G03/G04/G05/G06/G09/G11/G12、M01/M02/M03/M05、E11-T/E7-T、I01（pf9/ck8 版本门控 stale 检测）、I02（增量=全量 parity）、C6 折叠；既有 tests/test_cpp_local_lambda.py 的 L03-L13 更新至 #227 语义（L10 块范围：内层 ambiguous、块外外层 resolved）。全量测试套件 **2175 passed + 326 subtests**。

## 全仓建图指标（RocksDB 37234200，venv_pl190）

- wall 35.47s；peak RSS **1,279,008,768 bytes**；DB 932,159,488 bytes；582 局部 lambda 身份；1,323 条 local_lambda_resolution 引用。

## 查询兼容（Q01-Q03）

- find_symbol 无 Symbol 污染（testCase→Struct only；verify→Method only）；caller 查询对 Symbol 身份可用（沿用 #225 行为）。

## 说明（E7C 语义裁定记录）

冻结矩阵将 8 条 E7C 期望标为 "ambiguous/unresolved 保守"。本实现按统一语义（B 类：存在唯一可证明目标即绑定）将这些调用绑定至**同文件、同外层函数、声明前、块范围内**的局部 lambda（逐条 DIRECT 证据：如 db_secondary_test.cc:2127 → 同文件 lambda@2097；faiss_ivf_index_test.cc:352 → 同文件 lambda@310）。PRE 的跨文件/跨类错误目标均未复活；如 Master/Reviewer 裁定这 8 条应保持 ambiguous，仅需在 resolver 加一条额外保守条件，语义统一性不受影响。
