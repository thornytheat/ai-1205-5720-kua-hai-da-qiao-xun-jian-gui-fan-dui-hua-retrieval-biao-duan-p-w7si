# 技术规格与契约规范 (`bridge_inspect_rag`)

## 1. 系统拓扑与模块依赖有向无环图

本项目采用 7 个物理隔离的领域子包，顶层仅通过 `pipeline.py`、`cli.py`、`server.py` 串联，模块间仅允许经 `contracts.py`、`service.py` 或 `__init__.py` 公开门面引用：

- `M1 cable_stay_resolver` -> `{core}`
- `M2 bridge_section_acl` -> `{core}`
- `M3 manual_epoch_pruner` -> `{core}`
- `M4 span_hybrid_retriever` -> `{core, M1.contracts, M2.contracts, M3.contracts}`
- `M5 defect_cite_verifier` -> `{core, M1.contracts, M4.contracts}`
- `M7 inspect_rag_receipt` -> `{core, M1..M5.contracts}`
- `M6 bridge_doc_ledger` -> `{core, M2.service, M3.service, M4.service, M7.service}`

## 2. 核心数据结构契约

### 2.1 字符偏移映射 (`TokenOffsetSpan` / `MeasuredMetric`)

- 对原始输入串 `raw_text` 逐簇构建 `norm_to_raw[k] = (raw_start, raw_end)`。
- 任意规范化后匹配区间 `[ns, ne)` 满足不变量：`raw_text[start:end] == raw_slice`，且单位统一归算为标准工程量纲：
  - 力：`MN -> 1000 * kN`
  - 应力：`GPa -> 1000 * MPa`
  - 长度：`cm -> 10 * mm`，`m -> 1000 * mm`

### 2.2 桥区标段 ACL 裁决 (`AclEvaluationDecision`)

- 规则元组 `(rule_id, role, section_code, contract_lot, effect, priority_tier, valid_from, valid_to)`。
- 仲裁排序键：`(-priority_tier, -(1 if effect == "DENY" else 0), -specificity, rule_id)`。
- 在 `deny_overrides_allow = true` 下，只要匹配的最高 `DENY` 层级 `>=` 最高 `ALLOW` 层级即判 `DENY`；未命中任何规则默认 `DENY` (`ACL_NO_MATCH_DEFAULT_DENY`)。

### 2.3 半开区间时效剪枝 (`EpochPruneReport`)

- 所有时间戳先解析为 UTC POSIX 秒 `t = parse_utc_timestamp(as_of_iso)`。
- 有效条文判定：`status not in {ABOLISHED, REVOKED, SUPERSEDED, RETIRED}` 且 `effective_from <= t < effective_to`（`effective_to is None` 表示长期有效）。
- 同族 `family_id` 若存在两个非废止条文满足 `max(s1, s2) < min(e1, e2)`，触发 `EPOCH_OVERLAP_CONFLICT` 并按 `(-manual_version, -effective_from_utc, clause_id)` 确定性择优。

### 2.4 混合检索评分、温度校准与 OOD 拒识 (`RetrievalCalibrationReport`)

- 稀疏路 BM25：$\text{IDF}(t) = \ln\left(1 + \frac{N - df_t + 0.5}{df_t + 0.5}\right)$，采用 Welford 单趟方差计算 $z_{\text{bm25}}$（标准差下限 $10^{-6}$）。
- 密集路向量：基于 `blake2b` 确定性 64 维符号特征哈希并做 $L_2$ 单位化，计算余弦相似度及 $z_{\text{dense}}$。
- RRF 与 IPS 融合分：
  $$S_i = \left(w_b z_{\text{bm25}, i} + w_d z_{\text{dense}, i} + w_r \cdot k_{\text{rrf}} \left(\frac{1}{k_{\text{rrf}} + r_{b,i}} + \frac{1}{k_{\text{rrf}} + r_{d,i}}\right)\right) \cdot \left(\frac{1}{\max(p_i, 0.25)}\right)^{\gamma}$$
- 稳定化 LogSumExp 与温度缩放 Softmax（含显式 `null_logit = 2.15`）：
  $$\text{LSE}(x) = m + \ln \sum_j \exp(x_j - m), \quad m = \max_j x_j$$
  $$E(x) = -T \cdot \text{LSE}(r / T)$$
- 当 $E(x) > \tau_{\text{energy}}$ 或 $\max \text{sim} < \tau_{\text{sim}}$ 或 $\max \text{overlap} < \tau_{\text{overlap}}$ 时触发 `OOD_REJECTED`。

### 2.5 乐观锁账本与缓存失效 (`LedgerMutationReceipt`)

- `epoch_state` 表维护 `manual_epoch` 与 `acl_epoch` 的单调版本号。
- SQLite `BEGIN IMMEDIATE` 事务内校验 `current_version == expected_version`，不一致抛出 `StaleVersionError`（HTTP 409 `STALE_VERSION_CONFLICT`）。
- 提交成功后更新 `epoch_hash`，同步清理 `bridge_section_acl`、`manual_epoch_pruner` 与 `span_hybrid_retriever` 内存缓存。
- 每次 manual 域提交（发布/废止/废止单/撤回）同时向 `manual_epoch_history(version, epoch_hash, source_event, clauses_json)` 写入该版本全量条文快照，供回执版本-证据一致性核验与当时判定复现。

### 2.6 废止单补录与既往工单复核 (`RepealOrder` / `ReviewQueueReport`)

- 废止单契约 `RepealOrder(order_id, clause_ids[], family_ids[], invalidated_at, recorded_at, actor, reason, status, idempotency_key, content_hash, prior_states, applied_epoch_version, withdrawn_*)`；`order_id` 即幂等键，`content_hash = sha256({order_id, sorted(clause_ids), sorted(family_ids), invalidated_at})[:16]`。
- 补录事务 `record_repeal_order_commit`：`BEGIN IMMEDIATE` 内先查 `repeal_orders`；同 `order_id` 且指纹一致 -> 直接回传已存单据、`idempotent_replay=True`、版本/事件/缓存均不变（并发同单由写锁串行化，仅一次生效）；同 `order_id` 指纹不一致 -> `RepealOrderConflictError`（HTTP 409 `REPEAL_ORDER_CONFLICT`）。新单将目标条文置 `ABOLISHED` 且 `effective_to = invalidated_at`（仍校验半开区间合法），推进 `manual_epoch`、写 `ledger_events(RECORD_REPEAL_ORDER)` 与 epoch history、插入 `repeal_orders`。
- 撤回事务 `withdraw_repeal_order_commit`：单据不存在 -> `RepealOrderNotFoundError`（HTTP 404 `REPEAL_ORDER_NOT_FOUND`）；已 `WITHDRAWN` -> 幂等返回。撤回时先把单据列状态置 `WITHDRAWN`，再对每个目标条文按**全部**关联废止单重算废止字段：仍有 `APPLIED` 单则保持 `ABOLISHED` 且 `effective_to = min(invalidated_at)`；无生效单则恢复最早一单 `prior_states` 记录的基线 `(status, effective_to)`。随后推进版本、写 `WITHDRAW_REPEAL_ORDER` 事件与 history 并失效下游缓存。
- 复核裁定 `adjudicate_review_queue(store)`：遍历 `audit_receipts` 中 `verdict == ISSUED` 且含 `grounded_citations` 的回执，以 `receipt.as_of_iso` 为工单判定时点 `T`，对每条引文取当前 `manual_clauses` 中该 clause 的区间 `[effective_from, effective_to)` 判定覆盖性：
  - `T >= effective_to` 且存在生效废止单 `invalidated_at <= T` -> `REPEAL_BACKDATED_BEFORE_ISSUANCE`，优先级 `CRITICAL`（倒填失效早于签发，依据自始丧失）；
  - 区间不覆盖但无倒填归因 -> `BASIS_NOT_EFFECTIVE_AT_ISSUANCE`，`HIGH`；引文条文已不在账本 -> `CITED_CLAUSE_MISSING_FROM_LEDGER`，`HIGH`；
  - 区间覆盖 `T` 但当前时刻已失效 -> `BASIS_ABOLISHED_AFTER_ISSUANCE`，默认不入队（`include_subsequent=True` 时以 `NORMAL` 返回），保证清单只回答“签发时依据是否已丧失”。
- 报告 `ReviewQueueReport` 含 `review_required_count/critical_count/high_count/normal_count` 与按 `(priority, issued_at, receipt_id)` 确定性排序的 `items`；每个 item 含逐引文 `CitationReview`（归因废止单、倒填标记、证据匹配）与 `reproduction`（基于 `receipt.manual_epoch_version` 对应 history 快照重算半开有效性并校验 `manual_version`、`clause.text[start:end]` 与摘录包含关系）。清单为纯派生视图：撤回后重算即更新，`audit_receipts` 与原始回执不被修改，可经 `GET /api/v1/bridge/receipts/{receipt_id}` 回查。
- 并发一致性：`BridgeInspectionPipeline.ask_inspection` 通过 `BridgeSQLiteStore.load_ledger_snapshot()` 在单个读事务内取得 epoch 状态与全部条文/ACL payload，回执记录的 `manual_epoch_hash/manual_epoch_version` 与引文取证内容来自同一快照代际。

## 3. 退化与错误原因码

| 原因码 | 语义 | 处置结果 |
|---|---|---|
| `OK` | 权限、时效、OOD 与跨度核验全部通过 | `ISSUED` |
| `ACL_DENIED` | 命中显式拒绝规则或请求标段不在授权范围 | `REJECTED` |
| `ACL_NO_MATCH_DEFAULT_DENY` | 未命中任何授权规则，默认拒绝 | `REJECTED` |
| `CLAUSE_ABOLISHED` | 条文已废止、撤销或超出 `[effective_from, effective_to)` | 检索前剪枝 |
| `CLAUSE_NOT_YET_EFFECTIVE` | 当前时间早于 `effective_from` | 检索前剪枝 |
| `EPOCH_OVERLAP_CONFLICT` | 同族条文生效区间存在重叠 | 标记冲突并按新版择优 |
| `OOD_REJECTED` | 分布外查询或低相关性触发能量拒识 | `REJECTED` |
| `CITATION_UNGROUNDED` | 引文切片无法回溯原文或偏移错位 | `REJECTED` |
| `STALE_VERSION_CONFLICT` | 账本提交携带过期版本号 | 回滚并拒绝 |
| `REPEAL_ORDER_CONFLICT` | 同一废止单号以不同效应指纹（目标/失效日）重试 | HTTP 409，拒绝第二次生效 |
| `REPEAL_ORDER_NOT_FOUND` | 撤回/查询的废止单号不存在 | HTTP 404 |
| `RECEIPT_NOT_FOUND` | 按回执号回查的签发记录不存在 | HTTP 404 |
| `REPEAL_BACKDATED_BEFORE_ISSUANCE` | 倒填失效日不晚于工单判定时点，签发依据自始丧失 | 旧工单进入 CRITICAL 复核清单 |
| `BASIS_NOT_EFFECTIVE_AT_ISSUANCE` | 引文区间在工单判定时点未覆盖（非倒填归因） | 旧工单进入 HIGH 复核清单 |
| `CITED_CLAUSE_MISSING_FROM_LEDGER` | 回执引文条文在当前账本中缺失 | 旧工单进入 HIGH 复核清单 |
| `BASIS_ABOLISHED_AFTER_ISSUANCE` | 签发时依据有效、其后才失效 | 默认不列入追溯复核，`include_subsequent` 时 NORMAL 提示 |
