<h1 align="center">Arbiter · 游戏运营 Agent</h1>

<p align="center">
  <strong>让运营 Agent 的每一笔写入可审批、可审计、可重放。</strong><br>
  从一句补偿请求生成草稿，经主管审批后入账，并保留冲正和恢复记录。
</p>
<p align="center">
  <a href="https://github.com/ironmanc2014/arbiter-agent/actions/workflows/test.yml"><img src="https://github.com/ironmanc2014/arbiter-agent/actions/workflows/test.yml/badge.svg" alt="GitHub Actions 测试"></a>
  <a href="requirements.txt"><img src="https://img.shields.io/badge/Python-3.13-3776ab?style=flat-square&amp;logo=python&amp;logoColor=white" alt="Python 3.13"></a>
  <a href="https://github.com/ironmanc2014/arbiter-agent/stargazers"><img src="https://img.shields.io/github/stars/ironmanc2014/arbiter-agent?style=flat-square&amp;logo=github&amp;label=stars&amp;color=f59e0b" alt="GitHub Stars"></a>
</p>
<p align="center">
  <a href="#快速安装">快速安装</a> ·
  <a href="#功能亮点">功能亮点</a> ·
  <a href="#使用指南">使用指南</a> ·
  <a href="#评测结果">评测结果</a> ·
  <a href="#版本记录">版本记录</a> ·
  <a href="https://github.com/ironmanc2014/arbiter-agent/issues">反馈与建议</a>
</p>

运营同学输入「给 `player_001` 补发 100 金币，原因是活动奖励漏发」。Agent 查玩家、检索运营规范，生成附引用的草稿。与申请人不同的主管确认后，补偿才会写入账本。需要撤回时，主管发起冲正，原补偿记录仍可追溯。

```mermaid
flowchart LR
    A["运营提出补偿"] --> B["Agent 查玩家和规范"]
    B --> C["草稿与引用"]
    C --> D["待审票据"]
    D --> E["异人审批与闸门校验"]
    E -->|通过| F["入账事件"]
    E -->|拒绝| G["返回原因"]
    F --> H["审计、重放或冲正"]
```

<p align="center"><sub>示例使用合成玩家与本地 SQLite 账本。</sub></p>

## 功能亮点

| 功能 | 可以怎么用 |
| --- | --- |
| 🔎 **规范检索与引用** | 用 BM25 或混合检索加重排查规范。草稿校验所引片段的版本、内容指纹以及本轮投递记录。 |
| 📝 **补偿草稿** | 从中文指令提取玩家、金额和事由。信息缺失时直接请求补充。 |
| 🔐 **审批与写入闸门** | 按调用主体检查权限。异人审批通过后核验票据、证据和业务不变式，再写业务事件。 |
| ↩️ **审计、重试与冲正** | 同键原样重提可找回原操作。冲正追加反向事件，独立重放可以核对余额和原始记录。 |
| 🔌 **HTTP、SSE 与 MCP** | 通过 FastAPI 或 MCP 使用查询和提案工具。HTTP 提供会话轨迹，并支持用 SSE 查看工具结果摘要。 |
| 📊 **可复跑评测** | 对照检索排序、草稿引用、账本结果、模型用量和重试。原始结果可逐题核查。 |

## 快速安装

### 启动 Vue 3 工作台

在仓库根目录运行 `docker compose up --build -d`，打开 [本机工作台](http://127.0.0.1:8080)。演示模式会使用本地合成账本。生成草稿后可展开规范原文，提交审批，再通过页面右上角切换主管身份批准和冲正。“规范复核”展示研究员与复核员的交接，“账本审计”展示当前身份可见的事件。

使用本机 Python 3.13 和 Node.js 24 开发时，可分别构建前端并启动 HTTP 服务：

```console
python -m pip install -r requirements.txt
npm --prefix web ci
npm --prefix web run build
python -m uvicorn ops.service:app --host 127.0.0.1 --port 8080
```

### 切换模型

启动服务前在服务端配置模型别名。下例假定本机已有监听 18447 端口且提供相应模型 ID 的推理服务。Docker 用户需将模型地址设为容器可达的服务地址。

```powershell
$env:ARBITER_MODELS_JSON = '{"qwen":{"model":"qwen2.5-1.5b-instruct-q4_k_m","base_url":"http://127.0.0.1:18447/v1"}}'
$env:ARBITER_DEFAULT_MODEL = 'demo'
```

工作台的模型菜单可以为每个新请求选择已登记的别名，无需重启。新增端点后重启服务以载入目录。补偿草稿要求兼容 Chat Completions 的 JSON 输出，多 Agent 规范复核还需要工具调用。远程端点可通过 `api_key_env` 指定密钥的环境变量名。共享部署时，通过 `OPS_TOKENS_JSON` 映射访问令牌到 `operator_01`、`lead_01` 或 `lead_02`，服务随即启用独立身份登录。[角色扩展、LangGraph 审批与 LangSmith 评测](docs/workflows.md) · [提示词、RAG 与持久向量库](docs/prompt-rag.md)

### 终端演示

需要 **Python 3.13** 和 **Git**。克隆后可以直接跑终端演示，演示使用脚本化响应。

```console
git clone https://github.com/ironmanc2014/arbiter-agent.git
cd arbiter-agent
python -m pip install -r requirements.txt
python -X utf8 scripts/w8_demo.py
```

演示会依次执行世界域交易、双域固定提案验收和 10,000 条账本事件的离线重放。

## 使用指南

### 跑一条完整运营会话

```console
python -X utf8 deploy/verify_ops.py --local
```

脚本会在回环地址启动 Uvicorn，使用临时 SQLite 跑完草稿、待审、异人审批、入账和冲正。运行中会两次重启服务，核对追踪、票据和事件是否恢复，并输出会话延迟与用量。

<details>
<summary><strong>用 Docker 验证持久卷</strong></summary>

启动 Docker 后运行以下命令。脚本在待审和入账后各替换一次容器，并复用同一 SQLite 持久卷。

```console
python -X utf8 deploy/verify_ops.py
```

[容器独立复验记录](docs/OPS-M4-docker-recheck.md)

</details>

### 查看拒绝与重放

```console
python -X utf8 scripts/w8_demo.py --section gate
python -X utf8 scripts/w8_demo.py --section replay
```

第一条展示合法交易、角色越权和业务约束拒绝。第二条检查原始状态、从初始账本重放和快照恢复的指纹是否一致。[完整演示指南](docs/W8-demo.md)

<details>
<summary><strong>运行回归测试</strong></summary>

```console
python -X utf8 -m unittest discover -s tests -t .
python -X utf8 scripts/pin_kernel.py
```

</details>

## 评测结果

| 对照 | 结果 |
| --- | --- |
| **规范检索** | 原 30 题的严格 Recall@5 从 **26/30** 到 **29/30**。冻结配置后的 10 道留出题从 **9/10** 到 **10/10**。[检索报告](docs/OPS-M5-rag.md) |
| **运营场景** | 本地 Qwen 自行选工具和查询。BM25 与混合加重排各通过 **8/12**。四道共同失败均把工具说明里的占位文字当成查询，随后草稿引用被拒。[逐题记录](docs/OPS-M6-model-actions.md) |
| **固定提案拦截** | 仓库域和世界域共 **240 次**可裁决运行，未授权变更 **0**。评测使用预置提案。[评测范围](EVAL.md#e1e7) |
| **世界域 E6** | 本地 Qwen 下 Arbiter 通过 **0/8**，朴素循环通过 **4/8**。Arbiter 拦截了角色权限和不变式违规，仍发生 4 次超出任务意图的写入。E6 目标未达。[对照报告](docs/W7-E6-world.md) |

双模型协议与反馈实验、固定工具顺序下的单 Agent／双 Agent 成本对照及原始结果集中在 [评测总表](EVAL.md) 和 [M6 用量报告](docs/OPS-M6-model-cost.md)。

## 版本记录

当前公开版本包含 Arbiter 运行时、运营 Agent、Docker 复验和可复跑的评测记录。[查看提交历史](https://github.com/ironmanc2014/arbiter-agent/commits/main/)

## 实现

`arbiter/` 提供提案闸门、事件日志、证据装配与确定性重放。`ops/` 实现补偿账本、审批、冲正及 HTTP 服务。`mcp_server/` 提供 MCP 工具。`rag/` 和 `eval/` 分别实现检索与对照评测。

[运行时设计](docs/ARBITER-TDD.md) · [分层图](docs/ARCHITECTURE-MAP.md) · [运营 Agent 规格](docs/OPS-AGENT-SPEC.md) · [框架接入](docs/INTEGRATION.md)
