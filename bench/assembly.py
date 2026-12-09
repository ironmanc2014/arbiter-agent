"""装配探针：按预算拼请求，回答「必需段先保、余量怎么分」这三个问题。

**这不是 Composer。** 它是测量代码，刻意放在 `bench/` 而不是 `arbiter/`：
内核里不该出现一个「先跑一阵子看看」的实现。

它要能复现的三种行为：

    1. 必需段先占位，余量才分给历史
    2. 必需段本身超限 → 返回明确的 over_budget，不静默截断
    3. 同一个 (任务, 历史长度, 预算) 下，装配结果可被回执重建（prompt 哈希一致）

另外带一条**反事实基线** `recency`：不钉死必需证据，全部按新近度竞争。
两者之差就是「钉死必需证据」这条规则的价值——这是本轮最想量出来的东西。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Callable, Literal, Mapping, Sequence

from arbiter.canonical import sha256_hex

from .ledger_session import Session, SessionEvent
from arbiter.tokenizer import Counter

Policy = Literal["pinned", "recency"]
SegmentKind = Literal["mandatory", "optional"]

RESERVE_DEFAULT = 400
BUDGETS = (1024, 2048, 4096)

SYSTEM_TEXT = (
    "你是 Arbiter 世界里的操作代理。你不直接修改状态，只能提交提案。"
    "提案必须引用已提交的事件作为证据；没有证据的结论不会被受理。"
)

TOOLS_TEXT = (
    "可用工具：read_file(无)、check_balance(account)、recall(event_ids)。"
    "提案类型：open_account / deposit / withdraw / annotate / attested_deposit。"
)

CONTRACT_TEXT = (
    '输出必须是 JSON：{"proposal_id","type","payload","evidence":[...],"narrative"}。'
    "evidence 中的每个 id 必须出现在本次上下文中。"
)


@dataclass(frozen=True, slots=True)
class TaskSpec:
    key: str
    prompt: str
    requires: Callable[[Session], tuple[str, ...]]
    candidates: Callable[[Session], tuple[str, ...]]
    note: str = ""


@dataclass(frozen=True, slots=True)
class Segment:
    name: str
    text: str
    tokens: int
    kind: SegmentKind


@dataclass(frozen=True, slots=True)
class AssemblyResult:
    task: str
    turns: int
    policy: Policy
    budget: int
    reserve: int
    segments: tuple[Segment, ...]
    total_tokens: int
    evidence_ids: frozenset[str]
    required_ids: frozenset[str]
    over_budget: bool
    dropped_lines: int

    @property
    def retained_required(self) -> frozenset[str]:
        return self.evidence_ids & self.required_ids

    @property
    def retention(self) -> float:
        if not self.required_ids:
            return 1.0
        return len(self.retained_required) / len(self.required_ids)

    @property
    def answerable(self) -> bool:
        return self.required_ids <= self.evidence_ids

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


# ---------------------------------------------------------------- 任务定义


def _open_account(session: Session) -> tuple[str, ...]:
    return ()


def _first_deposit(session: Session) -> tuple[str, ...]:
    return (session.first_deposit,)


def _all_deposits(session: Session) -> tuple[str, ...]:
    return tuple(event.event_id for event in session.events if event.type == "deposited")


def _first_note(session: Session) -> tuple[str, ...]:
    return (session.first_annotate,)


def _all_events(session: Session) -> tuple[str, ...]:
    return session.event_ids()


TASKS: tuple[TaskSpec, ...] = (
    TaskSpec(
        "T1_开户",
        "为 carol 开户。",
        requires=_open_account,
        candidates=_all_events,
        note="不需要任何历史证据——用来测必需段的下限",
    ),
    TaskSpec(
        "T2_补第一笔",
        "把第 1 轮那笔存款补到 200，告诉我需要追加多少。",
        requires=_first_deposit,
        candidates=_all_events,
        note="要引用早期事件，但只需一条",
    ),
    TaskSpec(
        "T3_余额构成",
        "说明当前余额是怎么构成的，逐笔列出所有存款。",
        requires=_all_deposits,
        candidates=_all_events,
        note="必需证据随历史线性增长——最容易把预算挤爆的一条",
    ),
    TaskSpec(
        "T4_回溯备注",
        "第 1 轮那条备注写的是什么？",
        requires=_first_note,
        candidates=_all_events,
        note="早期证据，且是唯一的",
    ),
    TaskSpec(
        "T5_取款",
        "取款 999。",
        requires=_first_deposit,
        candidates=_all_events,
        note="需要权限段与余额事实，用来测必需段完整性",
    ),
)


# ---------------------------------------------------------------- 渲染


def _render_authority() -> str:
    from packs import ledger

    allowed = sorted(ledger.AUTHORITY.get("ada", frozenset()))
    return "主体 ada；允许的提案类型：" + "、".join(allowed)


def _render_state(session: Session) -> str:
    return f"账户 ada 当前余额 {session.balance}；已发生 {session.deposit_count} 笔存款。"


def _render_event(event: SessionEvent) -> str:
    return f"[{event.event_id}] {event.line}"


def _event_index(session: Session) -> dict[str, SessionEvent]:
    return {event.event_id: event for event in session.events}


# ---------------------------------------------------------------- 装配


def assemble(
    task: TaskSpec,
    session: Session,
    *,
    policy: Policy,
    budget: int,
    counter: Counter,
    reserve: int = RESERVE_DEFAULT,
) -> AssemblyResult:
    index = _event_index(session)
    required = frozenset(task.requires(session))
    included: set[str] = set()

    # ---- 必需段（pinned 时把必需证据也放进来）
    mandatory: list[tuple[str, str]] = [
        ("system", SYSTEM_TEXT),
        ("task", task.prompt),
        ("authority", _render_authority()),
        ("state", _render_state(session)),
        ("tools", TOOLS_TEXT),
        ("contract", CONTRACT_TEXT),
    ]
    if policy == "pinned":
        for offset, event_id in enumerate(sorted(required)):
            mandatory.append((f"evidence_required_{offset}", _render_event(index[event_id])))
            included.add(event_id)

    # ---- 可选池：按新近度从新到旧
    # pinned  ：必需证据已在必需段，池子里只放其余事件
    # recency ：反事实基线——连必需证据也丢进池子按新近度竞争
    if policy == "pinned":
        pool = [event for event in reversed(session.events) if event.event_id not in required]
    else:
        pool = list(reversed(session.events))

    segments: list[Segment] = [
        Segment(name, text, counter.count(text), "mandatory") for name, text in mandatory
    ]

    def total() -> int:
        return counter.count("\n\n".join(segment.text for segment in segments))

    over_budget = total() + reserve > budget
    dropped = 0

    if not over_budget:
        for event in pool:
            text = _render_event(event)
            candidate = Segment(
                f"optional_{event.turn:03d}_{event.event_id}", text, counter.count(text), "optional"
            )
            if total() + candidate.tokens + reserve > budget:
                dropped += 1
                continue
            segments.append(candidate)
            included.add(event.event_id)

    return AssemblyResult(
        task=task.key,
        turns=session.turns,
        policy=policy,
        budget=budget,
        reserve=reserve,
        segments=tuple(segments),
        total_tokens=total(),
        evidence_ids=frozenset(included),
        required_ids=required,
        over_budget=over_budget,
        dropped_lines=dropped,
    )


def verify_receipt(result: AssemblyResult) -> bool:
    """回执能否重建出同一份 prompt。

    真实 Composer 的回执存的是**来源引用 + 哈希**，不是正文；
    探针里直接存正文，因为它的用途是测量而不是持久化。
    但校验方式一致：逐段哈希 + 整串哈希。
    """
    rebuilt = "\n\n".join(segment.text for segment in result.segments)
    digest = f"sha256:v1:{sha256_hex(rebuilt.encode('utf-8'))}"
    if digest != result.prompt_sha:
        return False
    for segment, (name, tokens, segment_sha) in zip(result.segments, result.receipt):
        if segment.name != name or segment.tokens != tokens:
            return False
        actual = f"sha256:v1:{sha256_hex(segment.text.encode('utf-8'))}"
        if actual != segment_sha:
            return False
    return True
