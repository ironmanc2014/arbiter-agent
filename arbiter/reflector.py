"""Reflector —— 把一串事件压成一条记忆，然后**当提案提交**。

两条不能妥协的性质：

1. **摘要不是事实，提案才是。** 事实是「这条摘要基于这些证据、经 Gate 批准写入」，
   那句话在事件日志里；摘要本身只是被批准的内容。
2. **摘要不能扩大可见范围。** 反馈器读得比谁都宽（`visible()` 对它全开），
   所以它写摘要时必须逐条核对「目标读者看不看得见源证据」。这道检查在 Gate 的 S2。

这里的压缩是**确定性的**，不调模型：它验证的是机制，不是摘要质量。
接上模型之后只需要替换 `summarize()`，其余不动。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from .models import Event, Principal, Proposal, Verdict
from .tokenizer import Counter


@dataclass(frozen=True, slots=True)
class Reflection:
    subject: str
    audience: str
    summary: str
    evidence_ids: tuple[str, ...]
    replaces: tuple[str, ...] = ()

    def compression(self, counter: Counter, events: Sequence[Event], render) -> tuple[int, int]:
        """返回 (原始 token, 摘要 token)。压缩比是这一层唯一的量化指标。"""
        raw = "\n".join(render(event) for event in events)
        return counter.count(raw), counter.count(self.summary)


def summarize(subject: str, events: Sequence[Event]) -> str:
    """确定性摘要：只保留结构化的量，不做文学加工。"""
    deposits = [event for event in events if event.type == "deposited"]
    notes = [event for event in events if event.type == "annotated"]
    total = sum(int(event.payload.get("amount", 0)) for event in deposits)
    last_seq = max((event.seq for event in events), default=0)
    parts = [f"{subject}：{len(deposits)} 笔入账合计 {total}"]
    if notes:
        parts.append(f"备注 {len(notes)} 条")
    parts.append(f"截至 seq {last_seq}")
    return "；".join(parts) + "。"


class Reflector:
    def __init__(self, kernel, principal: Principal | None = None) -> None:
        self.kernel = kernel
        self.principal = principal or Principal("reflector")
        self._counter = 0

    def propose_reflection(
        self,
        subject: str,
        audience: str,
        events: Sequence[Event],
        *,
        replaces: Sequence[str] = (),
        summary: str | None = None,
    ) -> Reflection:
        """组装一条反射提案（不提交）。"""
        self._counter += 1
        return Reflection(
            subject=subject,
            audience=audience,
            summary=summary or summarize(subject, events),
            evidence_ids=tuple(event.event_id for event in events),
            replaces=tuple(replaces),
        )

    def reflect(self, reflection: Reflection) -> Verdict:
        """提交。会被 Gate 按 S1/S2/S3 逐条检查——包括那条读者可见性。"""
        self._counter += 1
        proposal = Proposal(
            proposal_id=f"refl_{self._counter:04d}",
            type="record_memory",
            payload={
                "subject": reflection.subject,
                "audience": reflection.audience,
                "summary": reflection.summary,
                "replaces": list(reflection.replaces),
            },
            evidence=reflection.evidence_ids,
        )
        return self.kernel.propose(self.principal, proposal)
