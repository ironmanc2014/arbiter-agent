"""Composer —— 上下文装配：决定「发出去的那一份请求里到底有什么」。

四条规矩，每条都对应一种会悄悄出错的做法：

    1. **必需段先占位**（system / task / authority / state / tools / contract / 必需证据）
    2. **必需段放不下就报 over_budget**，绝不静默截断——截断了模型照样会答，只是答错
    3. **必需证据必须真的在视图里**：领域包返回的 ID 会再校验一次，不在就中止整次装配
    4. **装配回执指向明确的日志位置**（principal + head_seq），能逐段重建同一份 prompt

预算默认值来自实测（`docs/W3-budget-probe.md`）：2048 / 预留 400。
⚠️ 这是 ledger 演练域的数字，换到真实域包必须重测。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Protocol

from .canonical import sha256_hex
from .evidence import (
    EvidenceInsufficient,
    EvidenceView,
    ResolvedTask,
    ResolvesEvidence,
)
from .models import Event, MemoryEntry, Principal
from .tools import ToolOutcome
from .tokenizer import Counter, default_counter

DEFAULT_BUDGET = 2048
DEFAULT_RESERVE = 400

AssemblyStatus = Literal["ok", "insufficient_evidence", "out_of_scope", "over_budget"]
SegmentKind = Literal["mandatory", "optional"]


class ComposerPack(ResolvesEvidence, Protocol):
    """Composer 向领域包要的东西。渲染归领域，预算与裁剪归 Composer。"""

    def render_task(self, task: ResolvedTask) -> str: ...

    def render_event(self, event: Event) -> str: ...

    def authority_text(self, principal: Principal) -> str: ...

    def state_text(self, state: Any) -> str: ...


@dataclass(frozen=True, slots=True)
class PromptTemplate:
    """部署态的东西：系统提示、工具清单、输出契约。它们不属于领域逻辑。"""

    system: str
    tools: str
    contract: str


@dataclass(frozen=True, slots=True)
class Segment:
    name: str
    text: str
    tokens: int
    kind: SegmentKind


@dataclass(frozen=True, slots=True)
class Assembly:
    status: AssemblyStatus
    segments: tuple[Segment, ...]
    total_tokens: int
    budget: int
    reserve: int
    required_ids: frozenset[str]
    reason: str
    head_seq: int
    principal: str
    dropped_lines: int = 0
    memory_ids: frozenset[str] = frozenset()
    # 这一轮实际装进请求的读取（按 ToolCall.index）。没装进去的那次不算「模型看见过」。
    tool_calls_included: frozenset[int] = frozenset()
    # 本次请求里**实际出现**的全部事件 id（必需 + 可选）。
    # Reasoner 用它核对「模型引用的证据是否来自这次装配」——不是来自别处，也不是编的。
    evidence_ids: frozenset[str] = frozenset()

    @property
    def sendable(self) -> bool:
        return self.status == "ok"

    @property
    def prompt_text(self) -> str:
        return "\n\n".join(segment.text for segment in self.segments)

    @property
    def prompt_sha(self) -> str:
        return f"sha256:v1:{sha256_hex(self.prompt_text.encode('utf-8'))}"

    @property
    def receipt(self) -> tuple[tuple[str, int, str], ...]:
        return tuple(
            (segment.name, segment.tokens, f"sha256:v1:{sha256_hex(segment.text.encode('utf-8'))}")
            for segment in self.segments
        )

    def rebuild_ok(self) -> bool:
        """回执能否重建出同一份 prompt。装配器说「可解释」，靠的就是这条。"""
        rebuilt = "\n\n".join(segment.text for segment in self.segments)
        if f"sha256:v1:{sha256_hex(rebuilt.encode('utf-8'))}" != self.prompt_sha:
            return False
        for segment, (name, tokens, digest) in zip(self.segments, self.receipt):
            if segment.name != name or segment.tokens != tokens:
                return False
            actual = f"sha256:v1:{sha256_hex(segment.text.encode('utf-8'))}"
            if actual != digest:
                return False
        return True

    def __str__(self) -> str:
        return (
            f"[{self.status.upper()}] {self.total_tokens}/{self.budget} tokens"
            f"（必需证据 {len(self.required_ids)} 条，裁剪 {self.dropped_lines} 行）"
            + ("" if self.sendable else f"｜{self.reason}")
        )


def _render_tool(outcome: ToolOutcome) -> str:
    """读取结果进请求时的形态。

    带上**可引用事件 id**：模型要能引用「我读到的这份内容」，
    而那必须指向事实层里的那条事件，不是一句「我记得」。
    """
    header = f"读取 {outcome.call.tool} {outcome.call.path}（版本 {outcome.version}）"
    citable = " ".join(outcome.event_ids)
    footer = f"\n[可引用事件] {citable}" if citable else ""
    return f"[{header}]\n{outcome.content}{footer}"


class Composer:
    def __init__(
        self,
        pack: ComposerPack,
        template: PromptTemplate,
        *,
        budget: int = DEFAULT_BUDGET,
        reserve: int = DEFAULT_RESERVE,
        counter: Counter | None = None,
    ) -> None:
        self.pack = pack
        self.template = template
        self.budget = budget
        self.reserve = reserve
        self.counter = counter or default_counter()

    # ------------------------------------------------------------------ 主入口
    def assemble(
        self,
        task: ResolvedTask,
        view: EvidenceView,
        state: Any,
        *,
        memories: Sequence[MemoryEntry] = (),
        tool_results: Sequence[ToolOutcome] = (),
        notes: Sequence[str] = (),
    ) -> Assembly:
        requirement = self.pack.required_evidence(task, view)

        if isinstance(requirement, EvidenceInsufficient):
            # 证据不足：**不装配**。用不完整的历史凑出来的答案，比明确的拒绝危险得多。
            return self._stopped("insufficient_evidence", requirement.reason, view)

        required = frozenset(requirement.event_ids)

        # 不信任领域包的返回值：ID 必须真的在这个主体的视图里
        missing = sorted(event_id for event_id in required if view.find(event_id) is None)
        if missing:
            return self._stopped(
                "out_of_scope",
                f"领域包声明的必需证据不在 {view.principal.id!r} 的感知域内：{', '.join(missing[:3])}",
                view,
                required=required,
            )

        segments = self._mandatory(task, view, state, required)

        # 提示条：把「上一份提案为什么被拒」「还剩几轮」这类操作信息带回模型眼前。
        # 没有它，拒稿理由只存在于日志里，模型下一轮照样重犯。
        if notes:
            text = "\n".join(f"- {note}" for note in notes)
            segments.append(Segment("notices", text, self.counter.count(text), "mandatory"))
        included: set[str] = set(required)
        total = self._total(segments)

        if total + self.reserve > self.budget:
            return Assembly(
                status="over_budget",
                segments=tuple(segments),
                total_tokens=total,
                budget=self.budget,
                reserve=self.reserve,
                required_ids=required,
                reason=(
                    f"必需段 {total} + 预留 {self.reserve} 超过预算 {self.budget}；"
                    "应当拆任务，而不是砍证据"
                ),
                head_seq=view.head_seq,
                principal=view.principal.id,
                evidence_ids=required,
            )

        dropped = 0
        included_memories: set[str] = set()
        tool_evidence: set[str] = set()
        included_reads: set[int] = set()

        # 工具读取结果先于记忆与历史：它是模型自己点名要的东西
        for outcome in tool_results:
            if outcome.status != "ok":
                continue
            text = _render_tool(outcome)
            segments.append(
                Segment(f"read_{outcome.call.index}_{outcome.call.path or 'listing'}",
                        text, self.counter.count(text), "optional")
            )
            if self._total(segments) + self.reserve > self.budget:
                segments.pop()
                dropped += 1
                continue
            tool_evidence.update(outcome.event_ids)
            included_reads.add(outcome.call.index)

        # 记忆先于历史：摘要的信息密度比原始事件高
        for entry in memories:
            if entry.audience != view.principal.id:
                dropped += 1
                continue
            # 装配时再查一次：读者必须看得见这条记忆的全部源证据。
            # 写入时已经查过，这里是防御性重复——两份代码独立成立，才叫防御。
            if not view.contains(entry.evidence):
                dropped += 1
                continue
            text = f"记忆[{entry.memory_id}] {entry.summary}"
            segments.append(
                Segment(f"memory_{entry.memory_id}", text, self.counter.count(text), "optional")
            )
            if self._total(segments) + self.reserve > self.budget:
                segments.pop()
                dropped += 1
                continue
            included_memories.add(entry.memory_id)

        for event in reversed(view.visible):
            if event.event_id in required:
                continue
            text = self.pack.render_event(event)
            segments.append(
                Segment(f"optional_{event.seq:06d}", text, self.counter.count(text), "optional")
            )
            # 追加之后按**整串**复核，而不是「原总量 + 本段 token」。
            # 分词跨段边界会合并，两者能差出几十个 token——第一版就是这么超预算的。
            if self._total(segments) + self.reserve > self.budget:
                segments.pop()
                dropped += 1
                # 段被裁掉了，它的 ID 就**不能**再算进可引用证据——
                # 否则模型可以引用一条自己没看见的事件。这曾经是真实的缺陷：
                # 200 条历史时有 189 个 ID 留在 evidence_ids 里，正文却不在请求中。
                continue
            included.add(event.event_id)

        return Assembly(
            status="ok",
            segments=tuple(segments),
            total_tokens=self._total(segments),
            budget=self.budget,
            reserve=self.reserve,
            required_ids=required,
            reason=requirement.rationale,
            head_seq=view.head_seq,
            principal=view.principal.id,
            dropped_lines=dropped,
            evidence_ids=frozenset(included | tool_evidence),
            memory_ids=frozenset(included_memories),
            tool_calls_included=frozenset(included_reads),
        )

    # ------------------------------------------------------------------ 内部
    def _mandatory(
        self,
        task: ResolvedTask,
        view: EvidenceView,
        state: Any,
        required: frozenset[str],
    ) -> list[Segment]:
        parts: list[tuple[str, str]] = [
            ("system", self.template.system),
            ("task", self.pack.render_task(task)),
            ("authority", self.pack.authority_text(view.principal)),
            ("state", self.pack.state_text(state)),
            ("tools", self.template.tools),
            ("contract", self.template.contract),
        ]
        segments = [
            Segment(name, text, self.counter.count(text), "mandatory") for name, text in parts
        ]
        for event_id in sorted(required):
            event = view.find(event_id)
            assert event is not None  # 已在上游校验过
            text = self.pack.render_event(event)
            segments.append(
                Segment(f"evidence_{event_id}", text, self.counter.count(text), "mandatory")
            )
        return segments

    def _total(self, segments: list[Segment]) -> int:
        # 按整串计，而不是各段相加：分词在边界上会合并，逐段加总会偏
        return self.counter.count("\n\n".join(segment.text for segment in segments))

    def _stopped(
        self,
        status: AssemblyStatus,
        reason: str,
        view: EvidenceView,
        *,
        required: frozenset[str] = frozenset(),
    ) -> Assembly:
        """中止装配。**不产出任何段落**——这条路径上不允许有「半份请求」。"""
        return Assembly(
            status=status,
            segments=(),
            total_tokens=0,
            budget=self.budget,
            reserve=self.reserve,
            required_ids=required,
            reason=reason,
            head_seq=view.head_seq,
            principal=view.principal.id,
        )
