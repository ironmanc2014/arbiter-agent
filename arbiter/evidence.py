"""证据视图与「必需证据」的类型。

这一层解决的是一句话：**哪些历史事实是这次装配必须带上的，由谁决定。**

答案：由**领域包**决定，但只能从**一个已经按感知域过滤过的只读视图**里决定。
Composer 负责装配与预算，并且会**再校验一遍**——领域包给出的 ID 必须真的在这个视图里。
不信任载荷，同样也不信任领域的返回值：这两条是同一条原则。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Protocol

from .models import Event, Principal


@dataclass(frozen=True, slots=True)
class ResolvedTask:
    """归一化之后的任务：类型 + 参数。

    请求方给的是自然语言与参数（账户、目标金额、第几条），
    由领域包解析成「需要引用哪些事件」。
    """

    kind: str
    params: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class EvidenceView:
    """绑定到 (Principal, head_seq) 的只读历史视图。

    构造时就已经按 `visible()` 过滤过，所以「在视图里」等价于「这个主体看得见」。
    必需证据与可选历史都从同一个视图取——这样装配回执能指回一个明确的日志位置，
    而不是「大概是那个时间点的历史」。
    """

    principal: Principal
    head_seq: int
    visible: tuple[Event, ...]
    # 日志里每条事件的**类型**（seq → type），不管这个主体看不看得见。
    # 类型是公开元数据，内容不是。有它才能判断「断档里夹的是不是会说话的事件」。
    log_types: Mapping[int, str] = field(default_factory=dict)

    @classmethod
    def build(cls, store: Any, pack: Any, principal: Principal, head_seq: int) -> "EvidenceView":
        all_events = list(store.iter_events(upto_seq=head_seq))
        visible = tuple(event for event in all_events if pack.visible(event, principal))
        return cls(
            principal=principal,
            head_seq=head_seq,
            visible=visible,
            log_types={event.seq: event.type for event in all_events},
        )

    # ---- 查询
    def find(self, event_id: str) -> Event | None:
        for event in self.visible:
            if event.event_id == event_id:
                return event
        return None

    def of_type(self, event_type: str) -> tuple[Event, ...]:
        return tuple(event for event in self.visible if event.type == event_type)

    def contains(self, event_ids: Iterable[str]) -> bool:
        known = {event.event_id for event in self.visible}
        return all(event_id in known for event_id in event_ids)

    # ---- 完整性
    def is_complete_for(self, since_seq: int, event_types: frozenset[str]) -> bool:
        """只看**任务相关的**事件类型，判断这段历史是否完整。

        为什么不能看全部：别的为主体写的私有记忆也占 seq，但它们与这个任务无关。
        按整段日志查断档，会把「一条看不见的记忆」误判成「账本证据缺失」——
        于是任务明明能答，却被退回证据不足。

        代价：泄露了「seq N 处发生过一条 memory_written」这个元数据（不含内容）。
        这是刻意的取舍：没有类型信息，就无法区分「缺了业务事件」和「缺了无关事件」。
        """
        missing = self._missing_seqs(since_seq, event_types)
        return not missing

    def is_complete(self, since_seq: int = 1) -> bool:
        """`[since_seq, head_seq]` 里的每一条事件是否都可见。

        这是「证据不足」能被检测出来的关键：如果可见事件的 seq 有断档，
        说明中间夹着这个主体看不见的事件——那么基于「全部历史」的结论必然是错的。

        没有这个检查，「列出全部存款」在只能看到一部分时会**安静地给出错误答案**，
        而安静的错误比明确的拒绝危险得多。
        """
        seen = {event.seq for event in self.visible if event.seq >= since_seq}
        expected = set(range(since_seq, self.head_seq + 1))
        return expected <= seen

    def hidden_gap(
        self, since_seq: int = 1, event_types: frozenset[str] | None = None
    ) -> tuple[int, int, int] | None:
        """返回第一段断档的 (起始 seq, 结束 seq, 缺失条数)，没有则返回 None。

        `event_types` 给定时只统计这些类型的隐藏事件——这是「按任务相关事件判断完整性」的入口。
        """
        missing = self._missing_seqs(since_seq, event_types)
        if not missing:
            return None
        start = missing[0]
        end = start
        for seq in missing[1:]:
            if seq != end + 1:
                break
            end = seq
        return (start, end, end - start + 1)

    def _missing_seqs(
        self, since_seq: int, event_types: frozenset[str] | None
    ) -> list[int]:
        visible_seqs = {event.seq for event in self.visible if event.seq >= since_seq}
        return sorted(
            seq
            for seq, event_type in self.log_types.items()
            if seq >= since_seq
            and seq not in visible_seqs
            and (event_types is None or event_type in event_types)
        )


@dataclass(frozen=True, slots=True)
class EvidenceResolved:
    """解析完成。空集合是合法的——表示这个任务确实不需要任何历史证据。"""

    event_ids: frozenset[str]
    rationale: str = ""


@dataclass(frozen=True, slots=True)
class EvidenceInsufficient:
    """证据不足。**装配应当停下**，而不是用不完整的历史凑一个答案。"""

    reason: str
    missing: tuple[str, ...] = ()


EvidenceRequirement = EvidenceResolved | EvidenceInsufficient


class ResolvesEvidence(Protocol):
    """领域包需要实现的那一个方法。

    它拿到的是：已归一化的任务 + 一个**已经按感知域过滤**的视图。
    它返回的 ID 会被 Composer 再校验一次——不在视图里的 ID 会让整次装配中止。
    """

    def required_evidence(
        self, task: ResolvedTask, view: EvidenceView
    ) -> EvidenceRequirement: ...
