# 架构与核心设计 · `bridge_inspect_rag` · 跨海大桥巡检规范对话检索与标段权限失效引擎

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）
- **核心机制**：面向桥梁养护工程师多轮索力/病害追问，执行 NFKC 字符偏移精确对齐、检索前桥区与标段 ACL 冲突裁决、半开区间管养规程时效剪枝、BM25+密集语义 Z-Score/RRF 混合检索与温度校准 OOD 拒识，以及 SQLite WAL 乐观锁发布撤销后的跨模块缓存失效。
- **业务场景**：桥梁养护工程师与巡检安全主管通过 CLI 或 JSON HTTP API 查询现行养护规程并生成绑定桥区权限的养护处置单，确保已废止旧条文与越权标段条文零泄露。

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| 归一全半角/单位并回指多轮构件与桥区，保留原始 `[start, end)` 字符偏移 | `POST /api/v1/bridge/ask` | `src/bridge_inspect_rag/cable_stay_resolver/stay_query_lexer.py` `src/bridge_inspect_rag/cable_stay_resolver/contracts.py` `src/bridge_inspect_rag/cable_stay_resolver/service.py` | `tests/test_cable_stay_resolver.py` |
| 按 `deny-overrides-allow` 与优先级确定性裁决桥区/标段 ACL 并缓存编译规则 | `POST /api/v1/bridge/ask` | `src/bridge_inspect_rag/bridge_section_acl/section_acl.py` `src/bridge_inspect_rag/bridge_section_acl/contracts.py` `src/bridge_inspect_rag/bridge_section_acl/service.py` | `tests/test_bridge_section_acl.py` |
| 按 `[effective_from, effective_to)` 半开区间屏蔽废止/未生效条文并检出时间重叠 | `POST /api/v1/bridge/ask` | `src/bridge_inspect_rag/manual_epoch_pruner/epoch_pruner.py` `src/bridge_inspect_rag/manual_epoch_pruner/contracts.py` `src/bridge_inspect_rag/manual_epoch_pruner/service.py` | `tests/test_manual_epoch_pruner.py` |
| `混合跨度检索校准` | 对授权且现行条文执行 BM25 + 哈希语义 Z-Score/RRF 融合、LogSumExp 稳定化与 OOD 拒识 | `src/bridge_inspect_rag/span_hybrid_retriever/span_retriever.py` `src/bridge_inspect_rag/span_hybrid_retriever/contracts.py` `src/bridge_inspect_rag/span_hybrid_retriever/service.py` | `tests/test_span_hybrid_retriever.py` |
| `病害引文核验出单` | 校验查询偏移与条文引文区间完全吻合，并依据告警/危急阈值生成处置单 | `src/bridge_inspect_rag/defect_cite_verifier/cite_verifier.py` `src/bridge_inspect_rag/defect_cite_verifier/contracts.py` `src/bridge_inspect_rag/defect_cite_verifier/service.py` | `tests/test_defect_cite_verifier.py` |
| `规程版本账本传播` | 基于 SQLite WAL 乐观锁发布/废止规程或变更 ACL，并联动失效 M2/M3/M4 缓存 | `src/bridge_inspect_rag/bridge_doc_ledger/doc_epoch_wal.py` `src/bridge_inspect_rag/bridge_doc_ledger/contracts.py` `src/bridge_inspect_rag/bridge_doc_ledger/service.py` | `tests/test_bridge_doc_ledger.py` |
| `巡检审计回执对账` | 持久化防篡改 SHA-256 巡检回执、账本事件日志并核验零废止条文泄露 | `src/bridge_inspect_rag/inspect_rag_receipt/rag_receipt.py` `src/bridge_inspect_rag/inspect_rag_receipt/contracts.py` `src/bridge_inspect_rag/inspect_rag_receipt/service.py` | `tests/test_inspect_rag_receipt.py` |
| 废止单补录与既往工单复核 | 废止单按 `order_id` 幂等落账（并发重试仅一次生效）、撤回时按全部关联单据重算条文状态；以工单判定时点 `as_of_iso` 对照当前有效半开区间裁定复核清单；回执记录 `manual_epoch_version` 并由 `manual_epoch_history` 快照核验版本-证据一致、复现当时判定 | `src/bridge_inspect_rag/bridge_doc_ledger/repeal_contracts.py` `repeal_wal.py` `review_queue.py` | `tests/test_repeal_review_queue.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | 同一桥区标段同时命中 `ALLOW` 与 `DENY` 规则：按 `(priority_tier, effect_rank, specificity, rule_id)` 确定性排序并执行同层 `DENY` 优先 | `src/bridge_inspect_rag/bridge_section_acl/section_acl.py:50` | `tests/test_bridge_section_acl.py::TestBridgeSectionAcl::test_deny_overrides_allow_order_invariant` |
| INV-02 | 规程切换时点恰好落在边界或同族两版时间区间重叠：统一转 UTC 秒按 `[effective_from, effective_to)` 判定并显式记录重叠冲突且按最高版本号择优 | `src/bridge_inspect_rag/manual_epoch_pruner/epoch_pruner.py:21` | `tests/test_manual_epoch_pruner.py::TestManualEpochPruner::test_half_open_boundary_blocks_old_and_activates_new` |
| INV-03 | 并发修订或陈旧客户端带过期版本号提交规程废止/ACL 变更：SQLite `BEGIN IMMEDIATE` 校验 `expected_version == actual_version`，不匹配即回滚抛 `StaleVersionError` | `src/bridge_inspect_rag/bridge_doc_ledger/doc_epoch_wal.py:91` | `tests/test_bridge_doc_ledger.py::TestBridgeDocLedger::test_optimistic_lock_rejects_stale_manual_publish` |
| INV-04 | 极高或极低相关性 Logits（`±500`）进入 Softmax/LogSumExp：减去局部最大值 `max(logits)` 执行稳定化 `stable_logsumexp` 与 `stable_softmax` | `src/bridge_inspect_rag/span_hybrid_retriever/span_retriever.py:18` | `tests/test_span_hybrid_retriever.py::TestSpanHybridRetriever::test_extreme_logits_logsumexp_and_softmax_decimal_oracle` |
| INV-05 | 分布外非桥梁查询或过自信 Logits 直接当真实概率放行：引入显式背景 `null_logit`、温度缩放降低 ECE 并按能量与混合相似度联合触发 `OOD_REJECTED` | `src/bridge_inspect_rag/span_hybrid_retriever/span_retriever.py:276` | `tests/test_span_hybrid_retriever.py::TestSpanHybridRetriever::test_temperature_calibration_reduces_ece_and_rejects_ood` |
| INV-06 | 文本含全角单位 `１４．２％`、`㎜`、Emoji `⚠️` 及组合重音符 `e\u0301`：按码点簇映射 `norm_to_raw` 偏移表，保证每个归一化 Token 精确切片回原文 | `src/bridge_inspect_rag/cable_stay_resolver/stay_query_lexer.py:82` | `tests/test_cable_stay_resolver.py::TestCableStayResolver::test_nfkc_emoji_and_combining_marks_offset_alignment` |
| INV-07 | BM25 与余弦相似度量纲不同直接相加，头部条文垄断排序：Welford 单趟 Z-Score 标准化 + RRF 倒数秩融合 + IPS 逆倾向加权纠偏 | `src/bridge_inspect_rag/span_hybrid_retriever/span_retriever.py:213` | `tests/test_span_hybrid_retriever.py::TestSpanHybridRetriever::test_rrf_zscore_scale_invariance_100x_bm25` |
| INV-08 | 规程发布撤销或桥区 ACL 变更后下游索引与决策缓存仍返回陈旧结果：账本提交后联动清空 `bridge_section_acl`、`manual_epoch_pruner` 与 `span_hybrid_retriever` 缓存并用 `epoch_hash + cfg_hash` 键控 | `src/bridge_inspect_rag/bridge_doc_ledger/service.py:51` | `tests/test_bridge_doc_ledger.py::TestBridgeDocLedger::test_publish_and_acl_update_propagate_cache_invalidation` |
| INV-09 | 同一废止单重试/并发补录重复生效：`repeal_orders.order_id` 主键 + `BEGIN IMMEDIATE` 先查后写 + 效应指纹，相同重试回传 `idempotent_replay` 且版本/事件不递增，不同指纹返回 409 | `src/bridge_inspect_rag/bridge_doc_ledger/repeal_wal.py` | `tests/test_repeal_review_queue.py::TestRepealReviewQueue::test_concurrent_same_order_submission_applies_once` |
| INV-10 | 倒填失效日早于工单签发导致旧处置失去依据：以回执 `as_of_iso` 与当前有效区间半开比较裁定 CRITICAL 复核清单；撤回后按实际有效规程重算且原回执可回查；并发读写下单读事务快照 + `manual_epoch_history` 保证回执规程版本与实际取证一致 | `src/bridge_inspect_rag/bridge_doc_ledger/review_queue.py` `core/bridge_sqlite.py` `pipeline.py` | `tests/test_repeal_review_queue.py` |
