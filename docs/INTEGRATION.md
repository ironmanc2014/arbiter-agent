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

## 已验证 / 未验证

| 项 | 状态 |
|---|---|
| `complete()` 形状与 LangChain `ChatModel` 一致 | 已验证（鸭子类型 + 9 条测试，含假对象） |
| `AIMessage.content` 提取 | 已验证（用假消息对象） |
| `propose` 工具返回可执行观测 | 已验证（accepted / rejected@s1 两条） |
| 真装 LangChain 跑通 | **未验证**（本机未安装，未跑过真实 `StructuredTool`） |
| LangGraph 状态图嵌入 | 未验证 |

最后两行是设计层面的推断，不是实测。要在简历上写「接过 LangChain」，
至少得装一次真跑一个最小 agent——这件事我没有做。
