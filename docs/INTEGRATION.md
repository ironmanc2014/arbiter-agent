# 把 Arbiter 接进 LangChain 这类框架

先说结论：**它们不是竞品，是两层。**

LangChain / LangGraph 决定「下一步做什么」；Arbiter 决定「这一步能不能落成事实」。
所以任何框架都能接，接法只有两种，取决于谁驱动循环。

能跑的桥接代码在 [`bench/framework_bridge.py`](../bench/framework_bridge.py)，
测试在 [`tests/test_framework_bridge.py`](../tests/test_framework_bridge.py)（没装 LangChain 也能跑）。

---

## A. 框架只当模型用（Arbiter 驱动）

Arbiter 的传输层只有一个方法：

```python
class ModelTransport(Protocol):
    def complete(self, request: ModelRequest) -> str: ...
```

所以接任何模型都是十行：

```python
from bench.framework_bridge import ChatModelTransport
from langchain_openai import ChatOpenAI

transport = ChatModelTransport(ChatOpenAI(model="deepseek-chat", temperature=0))
```

`ChatModelTransport` 只做一件事：`.invoke(prompt)` 之后从 `AIMessage.content` 里取正文。
取不到就抛 `TypeError`——**不返回空串**，否则接错了会被记成模型的 `bad_json`，
排查方向直接从"框架接错"歪到"模型输出坏了"。

这条路径适合：你要的是可重放、可审计的自动化，循环逻辑由 Arbiter 掌控。

---

## B. 框架驱动循环（Arbiter 只做准入）

用 LangGraph / AgentExecutor 编排，把 Arbiter 暴露成一个 `propose` 工具：

```python
from langchain_core.tools import StructuredTool
from bench.framework_bridge import PROPOSE_TOOL_SCHEMA, propose

def _propose(type: str, payload: dict, evidence: list[str]):
    return propose(kernel, principal, type=type, payload=payload, evidence=evidence)

tool = StructuredTool.from_function(
    func=_propose,
    name=PROPOSE_TOOL_SCHEMA["name"],
    description=PROPOSE_TOOL_SCHEMA["description"],
)
```

工具**不直接改状态**，它返回：

```python
{"decision": "rejected", "layer": "s1", "reason": "主体 'visitor' 无权提出 'offer_trade'"}
```

```python
{"decision": "accepted", "layer": "", "reason": ""}
```

### 这里是整座桥的成败所在

拒稿观测**绝不能压成布尔值**。

实测过：同一批五道题、两臂调用次数相同（69 次），只把「拒绝」换成「拒绝 + 哪条规则 + 下一步改什么」，
成功率从 **5/15 升到 14/15**。原因很直接——只说"不行"时，模型下一轮拿到同一份上下文，
只会重复提交同一份内容；给出规则，它才可能改对。

对应到 LangChain：工具的返回值就是 agent 的 observation。你把它写成 `False`，
框架再好也救不回来。

---

## 两条接法的分工表

| | A：Arbiter 驱动 | B：框架驱动 |
|---|---|---|
| 谁决定下一步 | Arbiter 的循环（`bench/repo_agent.py`） | 框架（LangGraph / AgentExecutor） |
| 谁决定能否落盘 | 闸门 | 闸门（同一个） |
| 工具 | Arbiter 内置只读工具 | 框架的工具全开，写操作必须走 `propose` |
| 适合 | 固定流程、强审计 | 开放式任务、多工具编排 |

B 接法有一个必须守的纪律：**框架里不能同时存在"能直接写状态"的工具**。
只要留一个后门，前面所有闸门都白建。这也是 Arbiter 内核只有两个 append 入口的原因。

---

## 可运行的集成

补偿请求通过 LangChain StructuredTool 提交后进入 LangGraph 的人工审批节点。SQLite 检查点保留待审状态，主管可以在重启后继续处理。规范复核使用独立的研究员和复核员，选定支持工具调用的模型时由 LangChain Agent 驱动。LangSmith SDK 支持本地评测和按配置上报工作区。[实现与运行方法](workflows.md)

通用桥接返回三种状态。待审时返回票号，拒绝时返回规则与原因，接受时返回 `accepted`。调用方可显式指定提案 ID。[桥接回归测试](../tests/test_framework_bridge.py) · [图与模型回归](../tests/test_workflows_graph.py)
