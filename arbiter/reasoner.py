"""Reasoner —— 把「模型说了什么」变成「一份能被闸门受理的提案」。

模型本身是不可信的传输层：它可能返回坏的 JSON、可能超时、可能引用一条**不在本次装配里**的事件。
所以这一层的职责不是「调用模型」，而是**把不可信的输出收紧到可信的形状**：

    1. JSON 解析
    2. 结构校验（type / payload / evidence 的形状）
    3. **证据来源校验**：引用的每条事件都必须出现在这次装配里
    4. 有限重试，预算耗尽后返回 degraded，由上层决定降级动作

第 3 条是这一层存在的核心理由。没有它，模型可以引用一条它「记得」但根本没看到的事实——
而那正是 W2 里 Article IV 想拦的幻觉，只是换了个入口。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Literal, Mapping, Protocol

from .canonical import canon, sha256_hex
from .composer import Assembly
from .models import Proposal
from .tools import ToolCall


class TransportTimeout(Exception):
    """传输层超时。与「返回了坏内容」不同：没有拿到任何东西。"""


class TransportFailure(Exception):
    """传输层故障（连接断开、5xx、限流）。"""


@dataclass(frozen=True, slots=True)
class ModelRequest:
    prompt: str
    prompt_sha: str
    attempt: int

    @property
    def key(self) -> str:
        """同一 prompt 的多次尝试共享这个键，便于把重试串起来审计。"""
        return f"{self.prompt_sha}#{self.attempt}"


class ModelTransport(Protocol):
    """模型传输层。

    刻意只暴露「发一段文本、收一段文本」：真实的 API 客户端、脚本化的假模型、
    回放历史记录，都实现这一个方法。Reasoner 不关心对面是人还是文件。
    """

    def complete(self, request: ModelRequest) -> str: ...


class ReasonerError(Exception):
    """模型输出没通过校验。`code` 是给上层做重试/熔断决策用的稳定标识。"""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


@dataclass(frozen=True, slots=True)
class ReasoningOutcome:
    status: Literal["ok", "failed"]
    proposal: Proposal | None
    attempts: int
    errors: tuple[str, ...]
    degraded: bool
    # 模型也可能返回「我要读一个文件」而不是提案。两者走同一条重试与校验路径，
    # 区别只在于这一轮结束之后要做什么。
    tool_call: ToolCall | None = None

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def __str__(self) -> str:
        mark = "OK" if self.ok else ("DEGRADED" if self.degraded else "FAILED")
        return f"[{mark}] 尝试 {self.attempts} 次" + (
            "" if self.ok else "｜" + " / ".join(self.errors[-2:])
        )


class Reasoner:
    def __init__(self, transport: ModelTransport, *, max_attempts: int = 3) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts 至少为 1")
        self.transport = transport
        self.max_attempts = max_attempts

    def reason(self, assembly: Assembly) -> ReasoningOutcome:
        """从装配好的请求拿到一份提案，或者耗尽预算后明确失败。"""
        if not assembly.sendable:
            return ReasoningOutcome(
                status="failed",
                proposal=None,
                attempts=0,
                errors=(f"装配不可发送：{assembly.status}",),
                degraded=True,
            )

        allowed = assembly.evidence_ids
        errors: list[str] = []

        for attempt in range(1, self.max_attempts + 1):
            request = ModelRequest(
                prompt=assembly.prompt_text,
                prompt_sha=assembly.prompt_sha,
                attempt=attempt,
            )
            try:
                raw = self.transport.complete(request)
            except (TransportTimeout, TransportFailure) as exc:
                errors.append(f"transport_timeout: {exc}")
                continue

            try:
                parsed = self._parse(raw, allowed, assembly, attempt)
            except ReasonerError as exc:
                errors.append(str(exc))
                continue
            if isinstance(parsed, ToolCall):
                return ReasoningOutcome(
                    status="ok",
                    proposal=None,
                    attempts=attempt,
                    errors=tuple(errors),
                    degraded=False,
                    tool_call=parsed,
                )
            return ReasoningOutcome(
                status="ok",
                proposal=parsed,
                attempts=attempt,
                errors=tuple(errors),
                degraded=False,
            )

        # 预算耗尽：不再重试，交给上层降级。**重试不是无限责任**。
        return ReasoningOutcome(
            status="failed",
            proposal=None,
            attempts=self.max_attempts,
            errors=tuple(errors),
            degraded=True,
        )

    # ------------------------------------------------------------------ 校验
    def _parse(
        self, raw: str, allowed: frozenset[str], assembly: Assembly, attempt: int
    ) -> Proposal | ToolCall:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            # 只报「Extra data」没法修。把出错位置**前后一小段原文**带出来，
            # 才看得出 JSON 对象后面跟了什么（多一个对象、还是解释性文字）。
            start = max(0, exc.pos - 30)
            excerpt = raw[start : exc.pos + 90].replace("\n", "⏎")
            raise ReasonerError(
                "bad_json",
                f"第 {exc.pos} 字节：{exc.msg}｜附近原文：…{excerpt}…",
            ) from exc

        if not isinstance(data, Mapping):
            raise ReasonerError("bad_schema", f"顶层必须是对象，得到 {type(data).__name__}")

        # 工具调用与提案是两种载荷，但共用同一套解析/重试/校验路径
        if data.get("action") == "tool":
            tool = data.get("tool")
            if not isinstance(tool, str) or not tool:
                raise ReasonerError("bad_schema", "工具调用缺少 tool 名字")
            args = data.get("args", {})
            if not isinstance(args, Mapping):
                raise ReasonerError("bad_schema", "工具调用的 args 必须是对象")
            # 目的可以在顶层，也可以塞在 args 里；后者要从参数中摘掉，别传给工具
            purpose = data.get("purpose")
            raw_args = dict(args)
            if purpose is None:
                purpose = raw_args.pop("purpose", None)
            if purpose is not None and not isinstance(purpose, str):
                raise ReasonerError("bad_schema", "purpose 必须是字符串")
            return ToolCall(
                index=attempt,
                tool=tool,
                args=raw_args,
                purpose=purpose.strip() or None if isinstance(purpose, str) else None,
            )

        proposal_type = data.get("type")
        if not isinstance(proposal_type, str) or not proposal_type:
            raise ReasonerError("bad_schema", "缺少 type，或它不是非空字符串")

        payload = data.get("payload")
        if not isinstance(payload, Mapping):
            raise ReasonerError("bad_schema", "payload 必须是对象")

        evidence_raw = data.get("evidence", [])
        if not isinstance(evidence_raw, list) or any(
            not isinstance(item, str) for item in evidence_raw
        ):
            raise ReasonerError("bad_schema", "evidence 必须是字符串数组")

        # 证据必须来自**这次装配**。这是本层最重要的一条。
        foreign = [event_id for event_id in evidence_raw if event_id not in allowed]
        if foreign:
            raise ReasonerError(
                "evidence_not_in_context",
                f"引用了本次装配之外的事件：{', '.join(foreign[:3])}"
                f"（本次共 {len(allowed)} 条可用）",
            )

        narrative = data.get("narrative")
        if narrative is not None and not isinstance(narrative, str):
            raise ReasonerError("bad_schema", "narrative 必须是字符串")

        proposal_id = data.get("proposal_id")
        if not isinstance(proposal_id, str) or not proposal_id:
            # 模型不该被要求编一个全局唯一 id；缺了就由这里派生一个可追溯的
            # 按**内容**派生，而不是按 prompt。
            # 按 prompt 派生时，重提若拿到同一份 prompt 就会得到同一个 id，
            # 于是「同一份申请再交一次」会被判重复——那是正确的幂等语义，
            # 但它会让「换一份内容重提」也走不到实质校验。实测里控制组就是这样被提前拦掉的。
            material = canon({"payload": dict(payload), "evidence": list(evidence_raw)})
            proposal_id = f"prop_{sha256_hex(material)[:12]}"

        return Proposal(
            proposal_id=proposal_id,
            type=proposal_type,
            payload=dict(payload),
            evidence=tuple(evidence_raw),
            based_on_version=assembly.head_seq,
            narrative=narrative,
        )


def degrade_level(outcome: ReasoningOutcome) -> str:
    """把失败映射到 ADR-009 的降级分级。

    这一层只给**建议**，真正的动作由调用方执行——Reasoner 不该知道业务怎么兜底。
    """
    if outcome.ok:
        return "L0"
    codes = {error.split(":", 1)[0] for error in outcome.errors}
    if "transport_timeout" in codes:
        return "L3"  # 连不上：直接走预置行为，别再等
    if "bad_json" in codes or "bad_schema" in codes:
        return "L2"  # 模型在说话，只是说错了：可以用模板兜
    return "L2"
