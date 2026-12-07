# 系统设计文档 · 跨海大桥巡检规范对话检索与标段权限失效（`bridge_inspect_rag`）

## 1. 系统定位与架构概览

- 领域：AI/ML - 搜索与推荐
- 核心机制：面向桥梁养护工程师多轮索力/病害追问，执行 NFKC 字符偏移精确对齐、检索前桥区与标段 ACL 冲突裁决、半开区间管养规程时效剪枝、BM25+密集语义 Z-Score/RRF 混合检索与温度校准 OOD 拒识，以及 SQLite WAL 乐观锁发布撤销后的跨模块缓存失效。
- 使用者与场景：桥梁养护工程师与巡检安全主管通过 CLI 或 JSON HTTP API 查询现行养护规程并生成绑定桥区权限的养护处置单，确保已废止旧条文与越权标段条文零泄露。
- **业务对象与输出**：对象：桥梁养护工程师多轮索力病害追问与管养规程版本链及桥区 ACL；结果：按生效时点屏蔽废止条文并绑定桥区权限的养护处置单
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| 索力病害多轮解析 | 归一全半角/单位并回指多轮构件与桥区，保留原始 `[start, end)` 字符偏移 | `POST /api/v1/bridge/ask` | `src/bridge_inspect_rag/cable_stay_resolver/stay_query_lexer.py` `src/bridge_inspect_rag/cable_stay_resolver/contracts.py` `src/bridge_inspect_rag/cable_stay_resolver/service.py` | `tests/test_cable_stay_resolver.py` |
| 桥区标段权限裁决 | 按 `deny-overrides-allow` 与优先级确定性裁决桥区/标段 ACL 并缓存编译规则 | `POST /api/v1/bridge/ask` | `src/bridge_inspect_rag/bridge_section_acl/section_acl.py` `src/bridge_inspect_rag/bridge_section_acl/contracts.py` `src/bridge_inspect_rag/bridge_section_acl/service.py` | `tests/test_bridge_section_acl.py` |
| 管养规程时效剪枝 | 按 `[effective_from, effective_to)` 半开区间屏蔽废止/未生效条文并检出时间重叠 | `POST /api/v1/bridge/ask` | `src/bridge_inspect_rag/manual_epoch_pruner/epoch_pruner.py` `src/bridge_inspect_rag/manual_epoch_pruner/contracts.py` `src/bridge_inspect_rag/manual_epoch_pruner/service.py` | `tests/test_manual_epoch_pruner.py` |
| 混合跨度检索校准 | 对授权且现行条文执行 BM25 + 哈希语义 Z-Score/RRF 融合、LogSumExp 稳定化与 OOD 拒识 | `POST /api/v1/bridge/ask` | `src/bridge_inspect_rag/span_hybrid_retriever/span_retriever.py` `src/bridge_inspect_rag/span_hybrid_retriever/contracts.py` `src/bridge_inspect_rag/span_hybrid_retriever/service.py` | `tests/test_span_hybrid_retriever.py` |
| 病害引文核验出单 | 校验查询偏移与条文引文区间完全吻合，并依据告警/危急阈值生成处置单 | `POST /api/v1/bridge/ask` | `src/bridge_inspect_rag/defect_cite_verifier/cite_verifier.py` `src/bridge_inspect_rag/defect_cite_verifier/contracts.py` `src/bridge_inspect_rag/defect_cite_verifier/service.py` | `tests/test_defect_cite_verifier.py` |
| 规程版本账本传播 | 基于 SQLite WAL 乐观锁发布/废止规程或变更 ACL，并联动失效 M2/M3/M4 缓存 | `POST /api/v1/bridge/ledger/publish` | `src/bridge_inspect_rag/bridge_doc_ledger/doc_epoch_wal.py` `src/bridge_inspect_rag/bridge_doc_ledger/contracts.py` `src/bridge_inspect_rag/bridge_doc_ledger/service.py` | `tests/test_bridge_doc_ledger.py` |
| 巡检审计回执对账 | 持久化防篡改 SHA-256 巡检回执、账本事件日志并核验零废止条文泄露 | `GET /api/v1/bridge/reconcile` | `src/bridge_inspect_rag/inspect_rag_receipt/rag_receipt.py` `src/bridge_inspect_rag/inspect_rag_receipt/contracts.py` `src/bridge_inspect_rag/inspect_rag_receipt/service.py` | `tests/test_inspect_rag_receipt.py` |
| 废止单补录与既往工单复核 | 废止单按 `order_id` 幂等落账（并发重试仅一次生效、指纹冲突拒绝）、撤回时按全部关联废止单与原始基线重算条文状态；以工单判定时点 `as_of_iso` 对照当前有效半开区间裁定需复核旧工单；回执绑定 `manual_epoch_version` 与 `manual_epoch_history` 快照，核验回执规程版本与实际取证一致并可复现当时判定 | `POST /api/v1/bridge/ledger/repeal` `POST /api/v1/bridge/ledger/repeal/withdraw` `GET /api/v1/bridge/review-queue` | `src/bridge_inspect_rag/bridge_doc_ledger/repeal_contracts.py` `repeal_wal.py` `review_queue.py` `src/bridge_inspect_rag/repeal_order.py` `review_queue.py` | `tests/test_repeal_review_queue.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 规则优先级冲突仲裁 | 同一桥区标段同时命中 `ALLOW` 与 `DENY` 规则；直觉处理易导致：按输入列表顺序覆盖，打乱规则顺序导致放行越权标段 | 按 `(priority_tier, effect_rank, specificity, rule_id)` 确定性排序并执行同层 `DENY` 优先 | `src/bridge_inspect_rag/bridge_section_acl/section_acl.py:50` | `tests/test_bridge_section_acl.py::TestBridgeSectionAcl::test_deny_overrides_allow_order_invariant` |
| 版本生效时间窗重叠控制 | 规程切换时点恰好落在边界或同族两版时间区间重叠；直觉处理易导致：闭区间双端命中或按数组先后随机取到旧版废止限值 | 统一转 UTC 秒按 `[effective_from, effective_to)` 判定并显式记录重叠冲突且按最高版本号择优 | `src/bridge_inspect_rag/manual_epoch_pruner/epoch_pruner.py:21` | `tests/test_manual_epoch_pruner.py::TestManualEpochPruner::test_half_open_boundary_blocks_old_and_activates_new` |
| 并发更新乐观锁冲突拦截 | 并发修订或陈旧客户端带过期版本号提交规程废止/ACL 变更；直觉处理易导致：后提交无条件覆盖新版本，导致已废止条文被回滚复活 | SQLite `BEGIN IMMEDIATE` 校验 `expected_version == actual_version`，不匹配即回滚抛 `StaleVersionError` | `src/bridge_inspect_rag/bridge_doc_ledger/doc_epoch_wal.py:91` | `tests/test_bridge_doc_ledger.py::TestBridgeDocLedger::test_optimistic_lock_rejects_stale_manual_publish` |
| 极端得分数值溢出稳定性 | 极高或极低相关性 Logits（`±500`）进入 Softmax/LogSumExp；直觉处理易导致：直接 `math.exp(500)` 抛出 `OverflowError` 或产生 `NaN/Inf` | 减去局部最大值 `max(logits)` 执行稳定化 `stable_logsumexp` 与 `stable_softmax` | `src/bridge_inspect_rag/span_hybrid_retriever/span_retriever.py:18` | `tests/test_span_hybrid_retriever.py::TestSpanHybridRetriever::test_extreme_logits_logsumexp_and_softmax_decimal_oracle` |
| 置信度校准与分布外拒识 | 分布外非桥梁查询或过自信 Logits 直接当真实概率放行；直觉处理易导致：未校准 Softmax 对财务报销等 OOD 输入给出高置信并误出单 | 引入显式背景 `null_logit`、温度缩放降低 ECE 并按能量与混合相似度联合触发 `OOD_REJECTED` | `src/bridge_inspect_rag/span_hybrid_retriever/span_retriever.py:276` | `tests/test_span_hybrid_retriever.py::TestSpanHybridRetriever::test_temperature_calibration_reduces_ece_and_rejects_ood` |
| 多字节混排与偏移映射保真 | 文本含全角单位 `１４．２％`、`㎜`、Emoji `⚠️` 及组合重音符 `e\u0301`；直觉处理易导致：先做 NFKC 归一化再切词导致原始文本 `[start, end)` 偏移错位 | 按码点簇映射 `norm_to_raw` 偏移表，保证每个归一化 Token 精确切片回原文 | `src/bridge_inspect_rag/cable_stay_resolver/stay_query_lexer.py:82` | `tests/test_cable_stay_resolver.py::TestCableStayResolver::test_nfkc_emoji_and_combining_marks_offset_alignment` |
| 多路异构分数融合与位置纠偏 | BM25 与余弦相似度量纲不同直接相加，头部条文垄断排序；直觉处理易导致：某一路分值放大 100 倍即主导结果，冷门疲劳条文被压制 | Welford 单趟 Z-Score 标准化 + RRF 倒数秩融合 + IPS 逆倾向加权纠偏 | `src/bridge_inspect_rag/span_hybrid_retriever/span_retriever.py:213` | `tests/test_span_hybrid_retriever.py::TestSpanHybridRetriever::test_rrf_zscore_scale_invariance_100x_bm25` |
| 版本与参数变更缓存自动失效 | 规程发布撤销或桥区 ACL 变更后下游索引与决策缓存仍返回陈旧结果；直觉处理易导致：仅写库不刷缓存或忽略配置哈希，导致新废止条文继续命中 | 账本提交后联动清空 `bridge_section_acl`、`manual_epoch_pruner` 与 `span_hybrid_retriever` 缓存并用 `epoch_hash + cfg_hash` 键控 | `src/bridge_inspect_rag/bridge_doc_ledger/service.py:51` | `tests/test_bridge_doc_ledger.py::TestBridgeDocLedger::test_publish_and_acl_update_propagate_cache_invalidation` |
| 倒填废止单的既往工单裁定 | 废止单补录的失效日可能早于旧工单签发/判定时点；直觉处理易导致：凡引用被废止条文的旧工单一律复核（漏掉时间比较）或一律不复核（已失去依据的处置继续沿用） | 以回执 `as_of_iso` 为判定时点，用当前有效区间半开比较：`T >= effective_to` 且归因到倒填废止单即判 CRITICAL 复核；清单纯派生、撤回后重算 | `src/bridge_inspect_rag/bridge_doc_ledger/review_queue.py` | `tests/test_repeal_review_queue.py::TestRepealReviewQueue::test_only_work_orders_issued_after_backdated_invalidation_are_flagged` |
| 废止单重试幂等与并发落账 | 网络重试或多线程同时补录同一废止单；直觉处理易导致：版本号与事件重复递增、条文被重复改写、复核清单抖动 | `repeal_orders.order_id` 主键 + `BEGIN IMMEDIATE` 内先查后写 + 效应指纹；相同重试回传 `idempotent_replay` 且不推进版本，指纹冲突返回 409 | `src/bridge_inspect_rag/bridge_doc_ledger/repeal_wal.py` | `tests/test_repeal_review_queue.py::TestRepealReviewQueue::test_concurrent_same_order_submission_applies_once` |
| 并发读写下回执版本-证据一致性 | 巡检读取与账本提交并发时，版本快照与条文列表分属两个事务；直觉处理易导致：回执记载的 `epoch_hash/version` 与实际引文内容来自不同代际，交班无法复现 | `ask_inspection` 用单读事务 `load_ledger_snapshot` 取版本+全部条文/ACL；回执记录 `manual_epoch_version`，每版本写 `manual_epoch_history`，并提供证据/判定复现核验 | `src/bridge_inspect_rag/core/bridge_sqlite.py` `src/bridge_inspect_rag/pipeline.py` | `tests/test_repeal_review_queue.py::TestRepealReviewQueue::test_concurrent_read_write_receipt_version_matches_evidence` |
| 撤回废止单后的状态收敛 | 撤回后复核清单必须随实际有效规程更新，且多张重叠废止单交错撤回不能错误复活仍被其他单废止的条文 | 撤回事务先置单据 WITHDRAWN，再按全部关联单据重算条文 `(status, effective_to)`（剩余生效单取最早失效日；无生效单恢复首单基线） | `src/bridge_inspect_rag/bridge_doc_ledger/repeal_wal.py` | `tests/test_repeal_review_queue.py::TestRepealReviewQueue::test_withdraw_repeal_clears_queue_but_keeps_issuance_records` |

## 4. 核心不变式与一致性约束

- 数值参考基线：极值 Logits `[500.0, 498.5, -500.0, 0.0]` 下 `stable_logsumexp` 相对 `Decimal(prec=80)` 参考基线绝对误差 `< 1e-6`。
- 废止零泄露不变量：所有已废止或未到生效时点的条文在检索前即被 M3 剪枝，M7 对账核验 `abolished_citation_leaks == []`。
- 幂等与缓存一致性：相同输入与相同账本版本下，处置单编号 `work_order_id` 完全一致且二次命中缓存；任一账本或温度变更立即失效对应缓存键。
- 废止单幂等不变量：同一 `order_id` 的相同废止单无论串行重试还是并发提交，账本 manual 版本仅递增一次、`RECORD_REPEAL_ORDER` 事件仅一条；不同效应指纹提交被拒绝。
- 复核裁定不变量：复核清单是回执与当前有效规程的纯派生视图；倒填失效日 `<=` 工单判定时点的引文工单必入 CRITICAL 清单，早于失效日签发的工单不入队；撤回全部关联废止单后清单清空，而 `audit_receipts` 原始签发记录与 `manual_epoch_history` 快照永久可回查、可复现。
- 回执版本一致性不变量：每张新回执的 `manual_epoch_version` 对应 `manual_epoch_history` 中同版本快照，其 `manual_epoch_hash` 相等且每条引文的 `manual_version` 与字符偏移切片可在该快照条文中核验通过。

## 5. 运行边界与非目标范围

- 当前版本基于 Python 3.11 纯标准库与本地 SQLite WAL 运行，不包含外部神经网络向量库或图像裂纹视觉检测推理模型。
