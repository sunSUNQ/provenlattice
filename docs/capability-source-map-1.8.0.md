# 1.8.0 功能与源码位置对应表 + 已验证/待核实清单

## 功能 ↔ 源码位置

| 功能 | Issue | 源码位置（merge 后 main） |
|---|---|---|
| E3 类外成员 owner 对齐 | #156 | `parsing/cpp.py` `_function`（scope.extend 显式段）+ `resolver.py`（owner_fallback/intended_source） |
| A1 预处理断链恢复 | #166 | `parsing/cpp.py`（`A1_FALLBACK_ERROR_THRESHOLD`/`_a1_error_span`/`_a1_merge_parsed`/fallback 入口） |
| A1 位置修复 | #171 | `parsing/cpp.py` `_a1_strip_directives`（字节保留置空） |
| R1 声明分支修复 | #167 | `parsing/cpp.py` `_function` 快路径 |
| W1 内存优化 | #164 | `incremental.py`（快照 id 集合/按需取行/早释）+ `storage.py` 只读查询 |
| W2 定向写 | #165 | `storage.py`（定向原语/`apply_local_update`）+ `incremental.py`（差异集/写切换/降级杆/可观测） |
| 版本门 | 系列 | `graph.py` `PARSER_FACTS_VERSION`=6、`resolver.py` `CALL_KIND_VERSION`=4、`incremental.py` `_parser_facts_current` |

## 已验证内容（开发机证据在案）

- 版本常量当前值（6/4）与所有声明入口 1.8.0 一致。
- CLI 命令清单（35）、GraphQuery 方法（26）由 `--help` 与 `dir()` 实测。
- A1 坐标对齐（openFile @109-129 == 真实行）、恢复率 96%、W1 -28.7%、W2 2.1s/parity True。
- 未实现项清单（见 README Roadmap / Known Limitations）与源码零冲突。

## 待核实内容

- tag 与 GitHub Release 执行后，README「版本状态」与 CHANGELOG 发布日期需最终一致（当前 tag 未执行）。
- PyPI 发布通道（未配置/未授权；与本文档无关但影响 README 中 install 描述的最终有效性）。
- 性能数据的多机复验（测试机器域，本任务边界外）。
