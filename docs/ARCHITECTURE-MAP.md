# 项目分层图：每一层做什么、用什么、属于 Agent 开发的哪一块

对照代码读。左边是层，右边是业界叫法，中间是"如果不是自己写，这部分通常由谁提供"。

---

## 一、全景

```
 ┌─ 10 交付层    README / EVAL / demo / Docker            （工程化）
 ├─  9 评测层    bench/ eval/ 归因码 双模型 A/B  E2 语料    （Evaluation & Observability）
 ├─  8 记忆层    reflector → memory 投影，audience 可见性   （Memory）
 ├─  7 循环层    repo_agent：装配→模型→工具→提案→判定       （Agent Loop）
 ├─  6 推理层    reasoner：传输/重试/降级/JSON 解析          （LLM I/O）
 ├─  5 上下文层  composer：预算/裁剪/证据投递/prompt_sha     （Context Engineering）
 ├─  4 工具层    tools + repo_tools：读取、版本、内容哈希     （Tool Calling / MCP）
 ├─  3 准入层    gate：S0–S3 + 票据 + 回执                   （Guardrails / HITL）
 ├─  2 领域层    packs/*：提案语义、权限、不变式、可见性      （Tool 语义 / 权限模型）
 └─  1 事实层    store：事件日志、链哈希、重放、快照          （Durable State）
```

---

## 二、逐层说明

### 1 · 事实层

| | |
|---|---|
| **代码** | `arbiter/store.py` `canonical.py` `models.py` `replay.py` `verify.py` `projection.py` |
| **做什么** | 只追加的事件日志；链哈希保证不被篡改；快照 + 锚点；从 `GENESIS` 独立重放；读模型投影 |
| **技术** | SQLite、SHA-256 规范化序列化（键排序、禁浮点、`sha256:v1:` 前缀）、事件溯源、链式哈希 |
| **属于** | **持久化状态 / 事件溯源**（业界也常叫 durable execution） |
| **框架对应** | LangGraph 的 checkpointer、Temporal 的 workflow history。**它们存图状态，我们存事实**——区别是：前者可以丢，后者不能 |

### 2 · 领域层

| | |
|---|---|
| **代码** | `packs/ledger.py`(487) `packs/repo.py`(373) `packs/world.py`(208) |
| **做什么** | 6 个函数：`expand`（提案→事件）、`apply`（纯函数改状态）、`invariants`、`visible`、`AUTHORITY`、`PROPOSAL_SPECS` |
| **技术** | 纯函数、frozen dataclass；`apply` 有"毒化时钟/随机"测试证明其纯度 |
| **属于** | **工具/动作的语义定义 + 权限模型** |
| **关键设计** | Agent 只能选**提案类型 + 参数**，不能指定事件类型——否则"未注册类型默认拒绝"是空话 |
| **框架对应** | MCP 的 tool schema（但 MCP 只描述参数，不描述权限和不变式） |

### 3 · 准入层

| | |
|---|---|
| **代码** | `arbiter/gate.py` `kernel.py` |
| **做什么** | S0 类型/载荷 → S1 权限 → S2 证据可见性 → S3 不变式；高风险进 PENDING 票据等回执；拒绝不落盘 |
| **技术** | deny-by-default 管线、票据、回执绑定基线版本 |
| **属于** | **Guardrails / 权限控制 / Human-in-the-loop**（JD 第 2 条的核心） |
| **框架对应** | LangGraph 的 `interrupt()` 只解决"暂停等人"，不解决"凭什么允许" |

### 4 · 工具层

| | |
|---|---|
| **代码** | `arbiter/tools.py` `packs/repo_tools.py` |
| **做什么** | `read_file` / `list_files`；结果带**版本 + 内容哈希 + 可引用事件 id**；区分「发起 / 读成功 / 真的进了请求」 |
| **技术** | 鸭子类型接口、内容寻址（blob sha） |
| **属于** | **Tool Calling / Function Calling** |
| **下一步** | 用 MCP 协议把它暴露给外部 Agent（JD 第 2 条） |
| **框架对应** | LangChain `BaseTool` / `StructuredTool` |

### 5 · 上下文层

| | |
|---|---|
| **代码** | `arbiter/composer.py` `tokenizer.py` `evidence.py` |
| **做什么** | 每轮装配：必填段 + 按预算装证据/历史/工具结果；裁剪；算 `prompt_sha`；返回**本轮真正可引用的证据 id 集合** |
| **技术** | tiktoken `o200k_base`、预算与预留、按整串复核（分词跨段会合并） |
| **属于** | **Context Engineering**——目前 Agent 工程里最被低估、也最影响成功率的一块 |
| **关键坑** | 裁掉的段，其事件 id 不能留在可引用集合里（v2.27 修的真实缺陷：189 个 id 没有正文） |
| **框架对应** | LangChain 的 retriever/memory 拼装；但它们通常不给你"这一轮到底投递了什么"的证据 |

### 6 · 推理层

| | |
|---|---|
| **代码** | `arbiter/reasoner.py` `bench/api_transport.py` `bench/framework_bridge.py` |
| **做什么** | 一个方法 `complete(request)->str` 的传输抽象；重试、降级、超时分类；把输出解析成「提案」或「工具调用」 |
| **技术** | OpenAI SDK（DeepSeek 兼容）、`response_format={"type":"json_object"}`、鸭子类型适配任意框架的 chat model |
| **属于** | **LLM I/O / 结构化输出** |
| **框架对应** | LangChain `ChatModel`（我们只依赖 `.invoke` 这一个形状，所以十行就接上了） |

### 7 · 循环层

| | |
|---|---|
| **代码** | `bench/repo_agent.py` `arbiter/executor.py` `packs/repo_exec.py` |
| **做什么** | 装配→模型→（要读就执行工具，要写就提交）→再装配；拒稿把**规则**喂回去再给一次；轮次预算 |
| **技术** | 同步循环、子进程执行器、拒稿反馈、步数预算 |
| **属于** | **Agent Loop**（ReAct 类的单步循环） |
| **实测** | 每轮只允许一个动作：4/20→10/20；拒稿给规则：5/15→14/15 |
| **框架对应** | LangGraph `StateGraph`、LangChain `AgentExecutor` |

### 8 · 记忆层

| | |
|---|---|
| **代码** | `arbiter/reflector.py` + `memory` 投影 |
| **做什么** | `memory_written` 事件 → 读模型；`audience` 可见性防止"摘要洗白"（把看不到的证据总结进记忆） |
| **属于** | **Memory** |
| **注意** | 这是**事实记忆**，不是向量记忆。向量记忆属于 RAG 层，目前**缺** |

### 9 · 评测层

| | |
|---|---|
| **代码** | `bench/repo_runner.py` `bench/repo_tasks.py` `eval/corpus.py` `eval/e2*.py` `eval/w7_gate*` |
| **做什么** | 20 题基准、五道判定、12 个稳定归因码、双模型 A/B、240 次 E2、40 组闸门回归、反例补丁（区分力） |
| **技术** | unittest、脚本化传输层、结构化 JSON 报告、spec 指纹 |
| **属于** | **Evaluation & Observability**——这是本项目**最强的一层**，也是 JD 第 4 条 |
| **框架对应** | LangSmith / LangFuse 提供 trace，但**不提供"判分有没有区分力"** |

### 10 · 交付层

`README.md` `EVAL.md` `docs/*` `scripts/w8_demo.py`。属于工程化与叙事。

---

## 三、缺的层（对着 JD）

| 缺 | 属于 Agent 开发的哪块 | 在计划书里的位置 |
|---|---|---|
| **RAG**（切分/embedding/混合检索/rerank） | **Retrieval / Knowledge** | M2、M5 |
| **MCP 协议层** | **Tool 协议 / 工具暴露** | M3 |
| **HTTP 服务、流式、容器** | **工程化上线** | M4 |
| **规划（Plan）** | **Task Planning** | 弱，目前是单步循环 |
| **Multi-Agent** | **编排** | M6 只做对照实验 |

**注意**：上面五块里，只有 RAG 和 MCP 是"从 0 到 1"；规划是"从弱到强"；服务和多 Agent 是"补齐面"。

---

## 四、一句话定位

**这个项目做的是 Agent 的"下半身"：状态、工具、权限、上下文、评测。**
缺的是"上半身"：检索、协议、服务。

大多数 Agent 项目只做上半身（接个模型、拉个 RAG、拼个 prompt），所以这个问题反过来——
**下半身才是生产里出事的地方，也是你八年服务端经验能直接变现的地方。**
