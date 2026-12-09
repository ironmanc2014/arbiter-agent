"""Gate —— 唯一的准入关卡（W2 实现 S0–S3，S4 的回执判定在 kernel 侧接上）。

三件事按顺序发生，任何一步失败都**不写状态**：

    S0  请求级：schema、重复 proposal_id
    S1  权限  ：提案类型已注册 + 该主体有权提 + agent_id 与身份一致
    S2  证据  ：引用的事件存在，且对该主体**可见**
    S3  不变式：在**影子状态**上应用后检查，真实状态一字未动

两条容易被写错的规则，这里刻意钉死：

1. **身份来自调用上下文。** `review()` 的 principal 由调用方注入，
   绝不从 `proposal.agent_id` 反推。后者只用来核对，不一致即拒并留档。
2. **未注册的类型默认拒绝。** 权限是白名单，不是黑名单；
   注册表里没有的 type 连「该不该允许」都不用讨论。

这个模块**不做 IO、不调模型、不做授权判断以外的事**——除了读 store 里的证据事件。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Callable, Mapping, Protocol, Sequence

from .models import Admission, Event, Principal, Proposal, StagedChange, Ticket, Verdict
from .store import SqliteStore


class ProposalError(ValueError):
    """提案载荷不合法（schema 级）。域包在 expand 里抛它。"""


@dataclass(frozen=True, slots=True)
class ProposalSpec:
    """一个提案类型的声明。

    `receipt_kind` / `receipt_binds` 是 W2 为 W4 预留的插槽：
    需要外部证据的提案，初审通过后进 PENDING，等回执回来再做绑定校验。
    """

    name: str
    produces: tuple[str, ...]
    receipt_kind: str | None = None
    receipt_binds: tuple[str, ...] = ()
    # 声明「这份提案写给谁看」的载荷字段。给了就要求：读者能看见全部源证据。
    # 这是防止 Reflector 用摘要洗白信息的那道闸。
    audience_field: str | None = None
    # 事件载荷里的 evidence 必须与提案证据一致，防止「闸门查一套、事件记另一套」
    mirrors_evidence: bool = False
    # 期望绑定值可以由领域包从 (载荷, 基线状态) **推导**，而不只是从载荷里抄字段。
    # 没有它，「回执绑定的是另一份补丁」这类错绑就查不出来——因为期望值根本不存在。
    derive_binds: Callable[[Mapping[str, Any], Any], Mapping[str, Any]] | None = None


class PackForGate(Protocol):
    """Gate 需要域包提供的东西（W2 切片）。"""

    PROPOSAL_SPECS: Mapping[str, ProposalSpec]
    AUTHORITY: Mapping[str, frozenset[str]]

    def expand(
        self, proposal_type: str, payload: Mapping[str, Any], base_seq: int
    ) -> tuple[StagedChange, ...]: ...

    def invariants(self, state: Any) -> list[str]: ...

    def visible(self, event: Event, principal: Principal) -> bool: ...


@dataclass(frozen=True, slots=True)
class Decision:
    """Gate 的产出：一个判定，加上（若通过）待提交的变更与授权凭据。"""

    verdict: Verdict
    staged: tuple[StagedChange, ...] = ()
    admission: Admission | None = None
    ticket: Ticket | None = None


def rejected(proposal_id: str, layer: str, reason: str) -> Decision:
    return Decision(verdict=Verdict("rejected", layer, reason, proposal_id))


class Gate:
    def __init__(self, pack: PackForGate) -> None:
        self.pack = pack

    # ------------------------------------------------------------------ 主入口
    def review(
        self,
        principal: Principal,
        proposal: Proposal,
        *,
        state: Any,
        store: SqliteStore,
        head_seq: int,
    ) -> Decision:
        # ---- S0 · 重复提案
        if store.get_proposal(proposal.proposal_id) is not None:
            return rejected(
                proposal.proposal_id,
                "s0",
                f"重复的 proposal_id：{proposal.proposal_id}（幂等语义见 ADR-013）",
            )

        # ---- S1 · 权限
        spec = self.pack.PROPOSAL_SPECS.get(proposal.type)
        if spec is None:
            return rejected(
                proposal.proposal_id,
                "s1",
                f"未注册的提案类型：{proposal.type!r}。白名单之外一律拒绝。",
            )

        allowed = self.pack.AUTHORITY.get(principal.id, frozenset())
        if proposal.type not in allowed:
            return rejected(
                proposal.proposal_id,
                "s1",
                f"主体 {principal.id!r} 无权提出 {proposal.type!r}",
            )

        if proposal.agent_id is not None and proposal.agent_id != principal.id:
            return rejected(
                proposal.proposal_id,
                "s1",
                f"自称身份 {proposal.agent_id!r} 与调用身份 {principal.id!r} 不符（审计告警）",
            )

        # ---- S2 · 证据
        evidence_problem = self._check_evidence(principal, proposal, spec, store)
        if evidence_problem is not None:
            return rejected(proposal.proposal_id, "s2", evidence_problem)

        # ---- S3 · 影子推演
        try:
            staged = self.pack.expand(proposal.type, proposal.payload, head_seq)
        except ProposalError as exc:
            return rejected(proposal.proposal_id, "s0", f"载荷不合法：{exc}")
        if not staged:
            return rejected(proposal.proposal_id, "s3", "提案没有产生任何变更")

        if spec.mirrors_evidence:
            # 闸门校验的是 proposal.evidence；事件里记的必须是同一份，不能各写一套
            expected = list(proposal.evidence)
            staged = tuple(
                replace(change, payload={**change.payload, "evidence": expected})
                for change in staged
            )

        violation = self._check_shadow(state, staged)
        if violation is not None:
            return rejected(proposal.proposal_id, "s3", violation)

        # ---- 通过初审：需要回执的进 PENDING，其余直接可提交
        if spec.receipt_kind is not None:
            ticket = Ticket(
                ticket_id=f"tkt_{proposal.proposal_id}",
                proposal_id=proposal.proposal_id,
                principal=principal.id,
                proposal_type=proposal.type,
                payload=dict(proposal.payload),
                based_on_version=state.version,
                receipt_kind=spec.receipt_kind,
                status="pending",
                created_seq=head_seq,
            )
            return Decision(
                verdict=Verdict(
                    "pending",
                    "s4a",
                    f"初审通过，等待 {spec.receipt_kind!r} 回执",
                    proposal.proposal_id,
                    ticket_id=ticket.ticket_id,
                ),
                staged=staged,
                ticket=ticket,
            )

        admission = Admission(
            proposal_id=proposal.proposal_id,
            principal=principal.id,
            proposal_type=proposal.type,
            based_on_version=state.version,
            decided_at_seq=head_seq,
            layer="s3",
        )
        return Decision(
            verdict=Verdict(
                "accepted", "s3", "通过 S1–S3", proposal.proposal_id
            ),
            staged=staged,
            admission=admission,
        )

    # ------------------------------------------------------------------ 证据
    def _check_evidence(
        self, principal: Principal, proposal: Proposal, spec: ProposalSpec, store: SqliteStore
    ) -> str | None:
        for event_id in proposal.evidence:
            event = store.get_event(event_id)
            if event is None:
                return f"引用了不存在的证据：{event_id}"
            if not self.pack.visible(event, principal):
                return (
                    f"证据 {event_id} 不在 {principal.id!r} 的感知域内"
                    "（它既不是该主体造成的，也不是公开事实）"
                )

        # 读者校验：摘要不能扩大可见范围。
        # 一个读得更多的反馈器，不能把 A 的私事写成给 B 看的摘要。
        if spec.audience_field:
            audience_id = proposal.payload.get(spec.audience_field)
            if not isinstance(audience_id, str) or not audience_id:
                return f"缺少 {spec.audience_field!r}：无法确定这份内容的读者"
            audience = Principal(audience_id)
            for event_id in proposal.evidence:
                event = store.get_event(event_id)
                if event is None:
                    return f"引用了不存在的证据：{event_id}"
                if not self.pack.visible(event, audience):
                    return (
                        f"目标读者 {audience_id!r} 看不见源证据 {event_id}——"
                        "摘要不能扩大可见范围"
                    )
        return None

    # ------------------------------------------------------------------ 不变式
    def _check_shadow(self, state: Any, staged: Sequence[StagedChange]) -> str | None:
        """在影子状态上应用，真实状态一字未动。

        注意这里刻意**不复用** `Event`：影子推演不需要链哈希，只需要 (seq, type, payload)。
        `apply` 只读这三个字段，所以 `StagedChange` 直接就能用。
        """
        shadow = state
        for change in staged:
            try:
                shadow = self.pack.apply(shadow, change)  # type: ignore[arg-type]
            except Exception as exc:  # noqa: BLE001 - 域包的结构性拒绝
                return f"影子推演在 seq {change.seq} 失败：{exc}"

        violations = self.pack.invariants(shadow)
        if violations:
            return "不变式被破坏：" + "；".join(violations)
        return None
