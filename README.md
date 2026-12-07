> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# `bridge_inspect_rag` · 跨海大桥巡检规范对话检索与标段权限失效引擎

基于 Python 3.11 纯标准库构建的纯后端 CLI + HTTP JSON 服务，面向跨海大桥巡检工程师的多轮病害追问，按生效时点屏蔽已废止养护条文并严格执行桥区与标段权限控制，最终输出带精确字符偏移引文与防篡改审计回执的养护处置单。

## 核心能力与子包架构

1. `cable_stay_resolver`：多轮斜拉索索力、短吊杆疲劳、箱梁裂缝、海工墩台冲刷追问解析；NFKC 与单位换算同步保留原文 `[start, end)` 字符偏移（``）。
2. `bridge_section_acl`：检索前桥区与标段权限裁决，支持规则乱序不变的 `deny-overrides-allow` 仲裁（``）与版本哈希缓存。
3. `manual_epoch_pruner`：按 UTC 半开区间 `[effective_from, effective_to)` 剪枝废止/未生效规程条文，并检出同族区间重叠冲突（``）。
4. `span_hybrid_retriever`：在授权且现行条文池上运行 BM25 + 64 维确定性语义哈希 Z-Score/RRF/IPS 混合检索（``）、`stable_logsumexp` 极值防护（``）与温度校准/能量 OOD 拒识（``）。
5. `defect_cite_verifier`：核验引文字符区间与查询偏移对齐度，依据警告/危急阈值生成 `ROUTINE_WATCH` / `SCHEDULED_REPAIR` / `EMERGENCY_CLOSURE` 处置单。
6. `bridge_doc_ledger`：基于 SQLite WAL 乐观并发锁发布/撤销规程条文与更新 ACL（``），并联动失效下游缓存（``）。
7. `inspect_rag_receipt`：生成带 SHA-256 摘要的巡检回执并执行零废止泄露核验对账。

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

## HTTP API 端点

- `GET /healthz`：服务存活与账本版本号状态
- `GET /routes`：路由索引
- `GET /api/v1/bridge/state`：规程/ACL 账本版本与各模块缓存统计
- `GET /api/v1/bridge/receipts`：最近巡检处置回执列表
- `GET /api/v1/bridge/reconcile`：回执摘要与废止条文零泄露对账
- `POST /api/v1/bridge/ask`：多轮对话巡检检索与养护处置单签发
- `POST /api/v1/bridge/ledger/publish`：乐观锁发布新规程条文
- `POST /api/v1/bridge/ledger/revoke`：乐观锁废止条文并失效缓存
- `POST /api/v1/bridge/acl/update`：乐观锁更新桥区标段 ACL 并失效缓存

## Docker Compose 部署

```bash
docker compose up --build
curl -s http://127.0.0.1:18620/healthz
```
