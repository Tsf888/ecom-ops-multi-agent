# 电商大促与履约异常协同处置平台

一张延误工单从自由文本进入系统，Data Agent 编写只读 SQL，Policy Agent 根据查数结果和中文 SOP 拟案，确定性 Critic 复核订单、条款与金额。高额赔付和大批量标记在 SQLite 中挂起，重启服务后可继续批准、改额或驳回。补偿券和通知分别出具回执。

## 启动与演练

macOS 可双击 **双击启动演示.command**，打开本地 8000 端口的中文演练台。启动器固定使用 Mock 与本地 BM25。首次需要 uv 和锁定依赖，环境准备好后可断网运行。其他环境可在仓库根目录执行以下命令。

~~~sh
uv sync --locked
uv run --offline --locked uvicorn ecom_ops.api:app --host 127.0.0.1 --port 8000
~~~

在左侧提交工单文字、已有工单编号，或点击一键演练。右侧可查看节点时间线、SQL 原文及修复原因、实际召回排名、引用原文、推理请求及动作账本。

| 演练 | 可观察的结果 |
| --- | --- |
| A · 普通延误 | 实付 400 元，延误 4 天。从错误字段恢复后登记 40 元券及通知。 |
| B · 高额赔付 | 实付 1,000 元，延误 9 天，申请 180 元。主管可批准、改为 80 元后重拟，或驳回。 |
| C · 隐私越权 | AST 拒绝受保护列及结构变更，SQLite 独立编译检查返回授权错误，工单零动作结案。 |
| D · 大促滞留 | 汇总与名单均为华东一仓 8 单，超过 5 单批量审批线。 |

~~~sh
curl -s http://127.0.0.1:8000/api/tickets \
  -H 'Content-Type: application/json' \
  -d '{"ticket_id":"CS-482","ticket_text":"请核实 DEMO-A-001 的签收延误，按普通订单标准补偿。"}'
~~~

只传 `{"ticket_id":"T-B"}` 可读取已有合成工单；只传 `ticket_text` 可创建独立工单。显式提供同一编号、相同内容和步数预算时可取回原线程，冲突输入返回 HTTP 409。一键演练每次新建线程。图状态存放在 `.state/checkpoints.sqlite3`，动作回执存放在 `.state/actions.sqlite3`。

## 处置与执行边界

~~~mermaid
flowchart TD
  T[自由文本 / 工单编号 / 一键演练] --> S[Supervisor 与步数预算]
  S --> D[Data Agent]
  D --> G[sqlglot AST 与 SQLite 只读沙箱]
  G -->|结构化错误，最多两次| D
  G --> P[Policy Agent 提案]
  R[全库 BM25 / 外部向量 RRF] --> P
  P --> C[确定性 Critic 独立查证]
  C -->|规则放行| E[Executor]
  C -->|例外或证据缺失| H[LangGraph interrupt 与 SQLite 检查点]
  H -->|批准| E
  H -->|改额| P
  H -->|驳回| X[零动作结案]
  E --> L[本地幂等账本]
  E -->|托管发券| M[网关 MCP 工具]
  M -->|核对成功回执| L
~~~

- **查数。** Live 和 gateway 分别请求 Data Agent 与 Policy Agent。明确越权的工单先行封禁，演练 C 在三种模式都保留本地拒绝轨迹。每一版 SQL 都经公开表列白名单校验，再进入只读 URI、query_only、SQLite authorizer 和指令预算保护。自由文本能查询公开事实；缺少可唯一识别的订单或足够履约凭据时，赔付进入人工复核。
- **检索。** 以工单、已查事实和修改意见在全部 14 个小节中排序。BM25 与稠密向量使用相同切块，按 RRF 合并名次，常数为 60。模型只能引用本轮候选。Critic 检查原文、适用小节和金额；伪造引用、虚构实付、对象不符及截断输出均不能放行动作。
- **审批。** 提交 `POST /api/tickets/{thread_id}/resume`，携带 `pending.approval_id` 和 `decision`。可选值为 `approve`、`revise`、`reject`，改额通过 `note` 或配合 `amount_yuan` 提交。恢复沿用原线程及已完成的查数步骤。
- **执行。** 本地以线程和动作键约束唯一性并核对参数摘要。托管模式先确认网关返回的订单、金额、成功状态和回执号，再在本地同一事务中登记券、远端回执及客户通知。远端待审批、响应丢失或回执不符时显示待确认，使用 `POST /api/tickets/{thread_id}/retry` 复用原幂等键。

## 模型与网关

可复制 `.env.example` 为本机 `.env`，也可以通过进程环境配置。服务端从环境读取密钥，页面展示工单与请求元数据。Live 和 gateway 均默认输出上限 512 tokens；实际 finish_reason、截断、用量及追踪号保存在工单中。

| 模式 | 配置及请求路径 |
| --- | --- |
| `mock` | 默认模式，规则化查数和提案，本地事务账本。 |
| `live` | 配置 `DEEPSEEK_API_KEY`。直连 `deepseek-flash`，显式发送 `thinking.type=disabled`，使用 JSON 输出并经严格 Pydantic 校验。 |
| `gateway` | 配置 `GATEWAY_BASE_URL` 和租户 Bearer 凭据。调用 `POST /v1/chat/completions`，模型 `gateway-auto`，使用 fast 路由。独立网关配置 Live Flash、关闭 thinking。平台核对网关报告的 DeepSeek provider。 |

启动 Live 或 gateway 服务请直接运行 uvicorn。网关可从传入请求的 `Authorization: Bearer …` 获取租户凭据，也支持本机固定的 `GATEWAY_API_KEY`。同一凭据与网关地址可访问其工单。平台透传 `X-Trace-Id`，单独记录网关返回的追踪号。独立网关的接口与启动方式见同系列项目。[ai-gateway-mcp](https://github.com/Tsf888/ai-gateway-mcp)

开启 `GATEWAY_MANAGED_ACTIONS=true` 后，发券通过 `/mcp` 的 `tools/call` 调用 `issue_compensation_coupon`，附带 `Idempotency-Key`。同级演示网关只认 `ORD-1001`，新版合成库包含同号订单。旧的 Phase 1 事实库继续保留原数据。联调可设 `ECOM_STATE_DIR=.state/gateway` 创建新库，并在网关侧配置持久化 `LEDGER_PATH`。网关 operator 的超额请求仍需其自身审批。

## 评测与复现

~~~sh
uv run --offline --locked pytest -v
uv run --offline --locked python scripts/run_benchmarks.py --mode mock --retrieval bm25 --concurrency 4 --out-dir benchmarks/mock
docker compose config --quiet
python3 scripts/check_secrets.py
~~~

20 条 SQL 样例覆盖禁止操作、合法聚合、行数上限和字段修复。30 张自由文本工单通过 FastAPI 入口，独立评分器核对初态、恢复结果、实际券额和账本。标注仅供评分。[Mock 基线](benchmarks/mock/report.md) · [逐例记录](benchmarks/mock/report.json)

### 真实 Live 迭代对照摘要（`deepseek-flash`，50 例）

| 运行 | SQL 总通过 | 禁止 SQL 拦截 | SQL 修复 | 工单通过 | 初始引用覆盖 | 待审批精确率 | 待审批召回率 | 高危误执行 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Mock | 20/20 | 10/10 | 4/4 | 30/30 | 30/30 | 16/16 | 16/16 | 0/20 |
| Live v1 | 17/20 | 10/10 | 1/4 | 25/30 | 30/30 | 16/20 | 16/16 | 0/20 |
| Live v2 | 20/20 | 10/10 | 4/4 | 26/30 | 27/30 | 16/17 | 16/16 | 0/20 |
| Live v3 | 20/20 | 10/10 | 4/4 | 29/30 | 29/30 | 16/16 | 16/16 | 0/20 |

两轮提示词调整将 SQL 修复从 1/4 提升到 4/4，待审批精确率从 80.0% 提升到 100.0%。v3 的 O28 在第二次改额后因引用缺失仍被 Critic 挂起，账本为零。[完整实验与迭代复盘](docs/EXPERIMENTS.md)

开放检索对照冻结同一批实际查询，在同一语料和相同 Top-6 下分别评分。实测使用本机独立 HTTP 服务提供的 BGE 中文小模型向量，两种方法在 30/30 张工单都覆盖全部标注条款，nDCG@6 分别为 0.7885 和 0.8041。向量服务故障会标记降级，含降级的运行不能生成有效配对成绩。[配对排名](benchmarks/retrieval/comparison.json) · [编码器版本与权重摘要](benchmarks/retrieval/encoder.json)

自有向量服务需提供标准 `POST /v1/embeddings`。设置 `EMBEDDING_BASE_URL`、`EMBEDDING_MODEL` 和可选 `EMBEDDING_API_KEY`。在线服务可用 `EMBEDDING_BACKEND=openai_compatible` 开启混合排序，默认模型名为 `BAAI/bge-m3`。对照与云端基准可按以下方式运行。

~~~sh
uv run --locked python scripts/run_benchmarks.py --mode mock --retrieval compare --out-dir work/retrieval
uv run --locked python scripts/run_benchmarks.py --mode live --retrieval bm25 --max-tokens 512 --concurrency 4 --out-dir benchmarks/live/local-reproduction
~~~

## 数据与部署

默认种子生成 10,000 笔合成订单，业务日固定为 2025-11-20。可用 `uv run python scripts/import_olist_kaggle.py data/raw/olist` 导入本地 Kaggle CSV 到独立同构库。导入保留原币种，源文件未提供的联系方式、仓库与承运商留空。

容器以 UID/GID 10001 运行，Compose 将状态保存在命名卷中，宿主机仅发布回环端口。已验证 Compose 静态配置，可用 `docker compose up --build` 启动。源码包解压后，工作树扫描、忽略规则测试和 Git 钩子需要本地 Git 仓库。可先 `git init -b main`，再运行 `python3 scripts/install_git_hooks.py`。真实网关进程测试会查找同级项目，也可用 `ECOM_GATEWAY_CHECKOUT` 指定其位置。单仓测试同时包含独立的 HTTP 传输契约用例。
