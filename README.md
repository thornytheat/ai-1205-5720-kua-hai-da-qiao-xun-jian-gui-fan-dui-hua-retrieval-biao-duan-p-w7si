> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# `bridge_inspect_rag` · 跨海大桥巡检规范对话检索与标段权限失效引擎

基于 Python 3.11 纯标准库构建的纯后端 CLI + HTTP JSON 服务，面向跨海大桥巡检工程师的多轮病害追问，按生效时点屏蔽已废止养护条文并严格执行桥区与标段权限控制，最终输出带精确字符偏移引文与防篡改审计回执的养护处置单。

## 核心能力与子包架构

1. `cable_stay_resolver`：多轮斜拉索索力、短吊杆疲劳、箱梁裂缝、海工墩台冲刷追问解析；NFKC 与单位换算同步保留原文 `[start, end)` 字符偏移（``）。
2. `bridge_section_acl`：检索前桥区与标段权限裁决，支持规则乱序不变的 `deny-overrides-allow` 仲裁（``）与版本哈希缓存。
3. `manual_epoch_pruner`：按 UTC 半开区间 `[effective_from, effective_to)` 剪枝废止/未生效规程条文，并检出同族区间重叠冲突（``）。
4. `span_hybrid_retriever`：在授权且现行条文池上运行 BM25 + 64 维确定性语义哈希 Z-Score/RRF/IPS 混合检索（``）、`stable_logsumexp` 极值防护（``）与温度校准/能量 OOD 拒识（``）。
5. `defect_cite_verifier`：核验引文字符区间与查询偏移对齐度，依据警告/危急阈值生成 `ROUTINE_WATCH` / `SCHEDULED_REPAIR` / `EMERGENCY_CLOSURE` 处置单。
6. `bridge_doc_ledger`：基于 SQLite WAL 乐观并发锁发布/撤销规程条文与更新 ACL（``），并联动失效下游缓存（``）；新增**废止单（Repeal Order）补录**：按 `order_id` 幂等提交（同一废止单重试只生效一次、并发提交仅一次落账）、支持撤回并按当前实际有效规程重建状态，废止单携带可倒填的失效日 `invalidated_at`。
7. `inspect_rag_receipt`：生成带 SHA-256 摘要的巡检回执并执行零废止泄露核验对账。
8. `bridge_doc_ledger.review_queue`：裁定既往处置工单是否需要复核——以回执的判定时点 `as_of_iso` 对照当前有效规程的半开区间 `[effective_from, effective_to)`，倒填失效日早于工单签发/判定时点的引用判为 `REPEAL_BACKDATED_BEFORE_ISSUANCE`（CRITICAL）；复核清单随废止单撤回实时重算，原签发回执始终可回查；每枚回执记录 `manual_epoch_version` 并可经 `manual_epoch_history` 复现当时判定、核验回执规程版本与实际取证内容一致。

## 快速运行（零第三方依赖）

```bash
# 1. 运行全量单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -v

# 2. 运行多轮巡检标准样例演示与退化边界验证
PYTHONPATH=src python3 -m bridge_inspect_rag.cli demo
PYTHONPATH=src python3 -m bridge_inspect_rag.cli degraded
PYTHONPATH=src python3 -m bridge_inspect_rag.cli inspect

# 3. 启动 HTTP JSON 服务（默认监听 8000，Docker Compose 映射宿主机 18620）
PYTHONPATH=src python3 -m bridge_inspect_rag.server --host 0.0.0.0 --port 8000
```

> 直接 `python3 -m pytest -q` 也可运行全量测试：仓库根 `conftest.py` 会把 `src` 加入 `sys.path`。

## 废止单补录 → 既往工单复核闭环

```bash
# 1) 先有一张按现行规程签发的旧处置单（判定时点 2026-07-01）
curl -s -X POST http://127.0.0.1:8000/api/v1/bridge/ask \
  -H 'Content-Type: application/json' \
  -d '{"turns":["北塔斜拉索索力偏差11.0%，如何处置？"],
       "engineer":{"engineer_id":"ENG-1","role":"senior_inspector",
                   "assigned_sections":["SEC-NORTH-TOWER"],"assigned_lots":["LOT-A1"]},
       "as_of_iso":"2026-07-01T00:00:00Z","trace_id":"TRC-OLD-1"}'

# 2) 补录废止单，失效日倒填到 2026-06-15（早于工单判定时点）
curl -s -X POST http://127.0.0.1:8000/api/v1/bridge/ledger/repeal \
  -H 'Content-Type: application/json' \
  -d '{"order_id":"REP-2026-001","clause_ids":["MC-CABLE-TENSION-V2"],
       "invalidated_at":"2026-06-15T00:00:00Z","actor":"safety_director"}'

# 3) 对账/巡检检索给出需要复核的既往处置清单（CRITICAL: 倒填失效早于签发）
curl -s http://127.0.0.1:8000/api/v1/bridge/review-queue
curl -s http://127.0.0.1:8000/api/v1/bridge/reconcile

# 4) 同一废止单网络重试：idempotent_replay=true，账本版本与事件不重复
curl -s -X POST http://127.0.0.1:8000/api/v1/bridge/ledger/repeal \
  -H 'Content-Type: application/json' \
  -d '{"order_id":"REP-2026-001","clause_ids":["MC-CABLE-TENSION-V2"],
       "invalidated_at":"2026-06-15T00:00:00Z"}'

# 5) 撤回废止单：条文按实际有效规程恢复，复核清单实时清空；原回执仍可回查
curl -s -X POST http://127.0.0.1:8000/api/v1/bridge/ledger/repeal/withdraw \
  -H 'Content-Type: application/json' -d '{"order_id":"REP-2026-001"}'
curl -s http://127.0.0.1:8000/api/v1/bridge/review-queue
curl -s http://127.0.0.1:8000/api/v1/bridge/receipts/RCPT-xxxx
```

CLI 等价入口：`python3 -m bridge_inspect_rag.cli repeal --order-id REP-2026-001 --clause-id MC-CABLE-TENSION-V2 --invalidated-at 2026-06-15T00:00:00Z`、`review`、`repeal-withdraw --order-id REP-2026-001`、`repeal-list`。

裁定口径：对每张 `ISSUED` 回执的每条接地引文，以回执 `as_of_iso` 为工单判定时点，用**当前有效规程**的半开区间 `[effective_from, effective_to)` 复核；若判定时点已落在失效端之后且存在倒填废止单，则判 `REPEAL_BACKDATED_BEFORE_ISSUANCE`（CRITICAL）。复核清单是派生视图，不修改也不删除历史回执；回执记录 `manual_epoch_version`，账本 `manual_epoch_history` 保存每个版本的全量条文快照，支持交班复现当时判定，并用 `BridgeDocLedgerService.verify_receipt_evidence` / `reproduce_receipt_judgment` 核验“回执记载的规程版本与实际取证内容一致”。

## HTTP API 端点

- `GET /api/v1/bridge/healthz`：服务存活与账本版本号状态
- `GET /routes`：路由索引
- `GET /api/v1/bridge/state`：规程/ACL 账本版本与各模块缓存统计
- `GET /api/v1/bridge/receipts`：最近巡检处置回执列表（支持 `?needs_review=true` 只返回命中复核清单的回执）
- `GET /api/v1/bridge/receipts/{receipt_id}`：按回执号回查原始签发记录（工单、引文、规程版本）
- `GET /api/v1/bridge/reconcile`：回执摘要与废止条文零泄露对账（内嵌 `review_queue` 复核清单）
- `GET /api/v1/bridge/review-queue`：**需要复核的既往处置清单**（按 CRITICAL/HIGH/NORMAL 排序，含逐引文裁定与交班复现证据）
- `GET /api/v1/bridge/repeal-orders` / `GET /api/v1/bridge/repeal-orders/{order_id}`：废止单列表与单据详情（含 APPLIED/WITHDRAWN 状态）
- `POST /api/v1/bridge/ask`：多轮对话巡检检索与养护处置单签发
- `POST /api/v1/bridge/ledger/publish`：乐观锁发布新规程条文
- `POST /api/v1/bridge/ledger/revoke`：乐观锁废止条文并失效缓存
- `POST /api/v1/bridge/ledger/repeal`：**补录废止单**（body：`order_id`、`clause_ids`、`invalidated_at`（可倒填）；同 `order_id` 重试返回 `idempotent_replay=true` 且版本不递增；兼容 `repeal_id`/`abolition_order_id`、`clause_id`、`effective_to`/`abolished_at` 等别名字段与 `/ledger/repeals`、`/ledger/abolition` 路径）
- `POST /api/v1/bridge/ledger/repeal/withdraw`：**撤回废止单**（body：`order_id`）；目标条文按其余有效废止单与原始基线重算，复核清单随即更新
- `POST /api/v1/bridge/acl/update`：乐观锁更新桥区标段 ACL 并失效缓存

## Docker Compose 部署

```bash
docker compose up --build
curl -s http://127.0.0.1:18620/healthz
```
