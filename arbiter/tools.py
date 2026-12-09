"""工具调用的最小类型。

这一版只做**读**：`list_files` 与 `read_file`。没有写工具——写永远是提案（ADR-006）。

一次读取要能被区分成三件事，缺一件就没法判断「模型到底看见没看见」：

    1. 模型**发起**了读取        → ToolCall
    2. 工具**读成功**了          → ToolOutcome.status / content_sha / version
    3. 内容**真的进了下一轮请求** → delivered_prompt_sha + delivered_evidence

第 3 项只有在装配发生之后才能回填，所以 `ToolOutcome` 是可变的记录对象，
而不是一个不可变的返回值——它描述的是一段**过程**，不是一次结果。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Mapping

ToolStatus = Literal["ok", "missing", "denied", "unsupported"]


@dataclass(frozen=True, slots=True)
class ToolCall:
    index: int
    tool: str
    args: Mapping[str, Any]
    # 模型自述的读取目的（可空）。它不参与判定，只在复盘时和实际读取、
    # 投递、最终改动放在一起看——「读了什么」之外的「为什么读」。
    purpose: str | None = None

    @property
    def path(self) -> str:
        value = self.args.get("path", "")
        return value if isinstance(value, str) else ""


@dataclass(slots=True)
class ToolOutcome:
    """一次工具调用的完整生命史。"""

    call: ToolCall
    status: ToolStatus
    # 从事实层的哪个版本读的——同一路径在不同版本可能内容不同
    version: int = 0
    content: str = ""
    content_sha: str = ""
    # 这条内容背后的事件 id：它们会成为下一轮里**可引用**的证据
    event_ids: tuple[str, ...] = ()
    detail: str = ""

    # 两段式：先记「已装入请求」，端点返回响应后才确认「已投递」
    staged_prompt_sha: str = ""
    delivered_prompt_sha: str = ""
    delivered_evidence: tuple[str, ...] = ()

    @property
    def staged(self) -> bool:
        return bool(self.staged_prompt_sha)

    @property
    def delivered(self) -> bool:
        """装入且确认——只有两者都成立才算模型真的看见了。"""
        return bool(self.delivered_prompt_sha)

    @property
    def size(self) -> int:
        return len(self.content.encode("utf-8"))

    def trace(self) -> dict[str, Any]:
        return {
            "index": self.call.index,
            "tool": self.call.tool,
            "path": self.call.path,
            "purpose": self.call.purpose,
            "status": self.status,
            "version": self.version,
            "content_sha": self.content_sha,
            "bytes": self.size,
            "staged": self.staged,
            "staged_prompt_sha": self.staged_prompt_sha,
            "delivered": self.delivered,
            "delivered_prompt_sha": self.delivered_prompt_sha,
            "delivered_evidence": list(self.delivered_evidence),
        }


@dataclass(slots=True)
class ReadTrace:
    """一次任务里的全部读取。顺序就是模型发起读取的顺序。"""

    outcomes: list[ToolOutcome] = field(default_factory=list)

    def add(self, outcome: ToolOutcome) -> None:
        self.outcomes.append(outcome)

    def mark_staged(self, prompt_sha: str, included: frozenset[int]) -> None:
        """装配成功、请求即将发出：记「已装入」。

        这一步**不代表模型看见了**——端点可能超时、可能返回坏 JSON。
        """
        for outcome in self.outcomes:
            if outcome.call.index not in included or outcome.staged or outcome.delivered:
                continue
            if outcome.status != "ok":
                continue
            outcome.staged_prompt_sha = prompt_sha

    def confirm_delivered(
        self, prompt_sha: str, evidence: tuple[str, ...], included: frozenset[int]
    ) -> None:
        """端点确实返回了响应，才确认投递。

        没等到响应的请求，哪怕内容确实发出去了，也只记为「已装入、未确认」。
        """
        for outcome in self.outcomes:
            if outcome.call.index not in included or outcome.delivered:
                continue
            if outcome.status != "ok":
                continue
            outcome.staged_prompt_sha = outcome.staged_prompt_sha or prompt_sha
            outcome.delivered_prompt_sha = prompt_sha
            outcome.delivered_evidence = tuple(
                event_id for event_id in outcome.event_ids if event_id in evidence
            )

    @property
    def delivered_paths(self) -> tuple[str, ...]:
        return tuple(o.call.path for o in self.outcomes if o.delivered)

    @property
    def read_paths(self) -> tuple[str, ...]:
        return tuple(o.call.path for o in self.outcomes if o.status == "ok")

    def summary(self) -> str:
        if not self.outcomes:
            return "无读取"
        parts = [
            f"{o.call.tool}:{o.call.path}={o.status}{'✓投递' if o.delivered else ''}"
            for o in self.outcomes
        ]
        return " | ".join(parts)
