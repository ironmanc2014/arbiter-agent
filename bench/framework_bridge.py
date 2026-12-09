"""把 Arbiter 接到外部 Agent 框架（LangChain / LangGraph / 自研循环）。

两个方向，职责不同，不要混：

    A. 框架只当模型用      Arbiter 驱动循环，框架提供 LLM
    B. 框架驱动循环        Agent 调 propose 工具，Arbiter 只做准入与记录

判据很简单：**谁决定"下一步做什么"**。Arbiter 从不决定这个——它只决定
"这一步能不能落成事实"。所以两种接法都不冲突。

这里只依赖鸭子类型（有 `.invoke(prompt)` 即可），不 import LangChain：
装了 `langchain_openai.ChatOpenAI`、`langchain_core.language_models` 里任何一个
都能直接塞进来，没装也能用假对象跑测试。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol
from uuid import uuid4

from arbiter.models import Principal, Proposal


class ChatLike(Protocol):
    """LangChain 的 ChatModel 满足这个形状：`.invoke(prompt) -> AIMessage | str`。"""

    def invoke(self, prompt: str) -> Any: ...


def _text_of(result: Any) -> str:
    """从 AIMessage / 字符串 / dict 里取正文。

    LangChain 返回的是消息对象，正文在 `.content`；有的模型把正文放进 dict。
    取不到就报错——不要静默返回空串，那会被解析成 bad_json，
    把「框架接错了」误记成「模型输出坏了」。
    """
    if isinstance(result, str):
        return result
    content = getattr(result, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(result, dict):
        for key in ("content", "text", "output"):
            value = result.get(key)
            if isinstance(value, str):
                return value
    raise TypeError(f"取不到正文：{type(result).__name__}")


@dataclass(slots=True)
class ChatModelTransport:
    """A 接法：把框架的 chat model 包成 Arbiter 的 `ModelTransport`。

    `ModelTransport` 只有一个方法 `complete(request) -> str`，所以这层永远是十行。
    """

    llm: ChatLike

    def complete(self, request: Any) -> str:
        return _text_of(self.llm.invoke(request.prompt))


# ------------------------------------------------------------------ B 接法
PROPOSE_TOOL_SCHEMA = {
    "name": "propose",
    "description": (
        "提交一个会改变状态的提案。工具不直接改状态：它返回 accepted / rejected 与拦截原因。"
        "被拒时按 reason 修正后重试，不要重复提交同一份内容。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "type": {"type": "string", "description": "提案类型，必须在授权白名单内"},
            "payload": {"type": "object"},
            "evidence": {
                "type": "array",
                "items": {"type": "string"},
                "description": "本轮上下文里出现过的可引用事件 id",
            },
        },
        "required": ["type", "payload", "evidence"],
    },
}


def observe(verdict: Any) -> dict[str, Any]:
    """把闸门的判定变成 agent 能照着做的观测。

    **这条返回值是整座桥的关键。** 实测过：拒稿时只说「不行」，模型会重复提交同一份；
    给出「哪条规则、下一步改什么」，五题三跑的成功率从 5/15 升到 14/15。
    所以桥接层绝不能把 verdict 压成一个布尔值。
    """
    if verdict is None:
        return {"decision": "rejected", "layer": "unknown", "reason": "没有产生判定"}
    if verdict.accepted:
        return {"decision": "accepted", "layer": "", "reason": ""}
    if verdict.pending:
        return {"decision": "pending", "layer": verdict.layer, "reason": verdict.reason,
                "ticket_id": verdict.ticket_id}
    return {
        "decision": "rejected",
        "layer": str(getattr(verdict, "layer", "")),
        "reason": str(getattr(verdict, "reason", "")),
    }


def propose(
    kernel: Any, principal: Principal, *, type: str, payload: dict, evidence: list[str],
    proposal_id: str | None = None,
) -> dict[str, Any]:
    """B 接法里那个工具的实现：提案 → 判定 → 可读观测。"""
    proposal = Proposal(
        proposal_id=proposal_id or f"lc_{uuid4().hex}",
        type=type,
        payload=payload,
        evidence=tuple(evidence),
    )
    return observe(kernel.propose(principal, proposal))
