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
