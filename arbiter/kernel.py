"""Kernel —— 业务对外的唯一门面。

**业务写入只能走 `propose()`。** `store.append()` 留在内核侧，只服务于引导与压测；
这不是靠约定，而是靠「调用方拿到的是 Kernel，拿不到 store」这个结构事实。

W2 的链路：

    提案 → S0 重复检查 → S1 权限 → S2 证据 → S3 影子不变式
         ├─ 无回执要求 → commit（一个事务）→ accepted
         └─ 需回执     → PENDING（落库，可跨重启）
                              ↓ attach_receipt
                           S4a 绑定校验 → S4b 判定 → commit → accepted

W3 前置：**进程内增量重放缓存**（见 2.9）。三条规矩：

    R1  缓存必须始终等于「从 genesis 重放到同一 seq」的结果
    R2  一次准入只读一次 (state, head_seq)，不许拿旧状态配新日志头
    R3  apply 全部成功之后才发布缓存；中途抛错则缓存原地不动
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Sequence

from .gate import Decision, Gate, PackForGate
from .models import (
    Admission,
    Principal,
    Proposal,
    Receipt,
    StagedChange,
    Verdict,
)
from .projection import MemoryProjection, Projection
from .replay import replay_from_genesis
from .store import DuplicateProposal, SqliteStore


@dataclass(slots=True)
class ReplayStats:
    """缓存行为的观测点。验收脚本靠它证明「重复读取没有做工作」。"""

    applies: int = 0
    full_builds: int = 0
    incremental_reads: int = 0

    def reset(self) -> None:
        self.applies = 0
        self.full_builds = 0
        self.incremental_reads = 0


@dataclass(slots=True)
class _Cache:
    """重放缓存。

    `cursor` 是**日志游标**（已消费到第几条事件），不是 `state.version`。
    两者会分开：快照锚点事件会推进游标，却不改变业务状态——
    如果拿 version 当游标，每写一次锚点就会重复消费或漏消费。
    """

    cursor: int
    state: Any


class Kernel:
    def __init__(
        self,
        store: SqliteStore,
        pack: PackForGate,
        *,
        projections: Sequence[Projection] | None = None,
    ) -> None:
        self.store = store
        self.pack = pack
        self.gate = Gate(pack)
        # 投影是可注入的：内核只负责「提交之后按顺序叫一遍」，不知道具体有哪些。
        self.projections: list[Projection] = (
            list(projections) if projections is not None else [MemoryProjection()]
        )
        self.replay_stats = ReplayStats()
        self._cache: _Cache | None = None
        # 投影失败不阻塞提交（TDD 2.8 R5），但必须可见（R4）——所以留下来而不是吞掉
        self.projection_errors: list[str] = []

    # ------------------------------------------------------------------ 读
    def state(self) -> Any:
        """当前状态。首次全量构建，之后只应用新增尾部。"""
        state, _ = self._view()
        return state

    @property
    def version(self) -> int:
        return self.state().version

    def _view(self) -> tuple[Any, int]:
        """**一次性**取出 (状态, 日志头)。

        R2 的落地：状态与 head_seq 必须来自同一次读取。
        分开取会得到「旧状态 + 新日志头」，影子推演用的 seq 就可能落到
        一个已经有事件的位置上——那种错误在单线程测试里几乎永远撞不到，
        但它是真的错。
        """
        head_seq = self.store.head_seq()
        cache = self._cache

        if cache is None or cache.cursor > head_seq:
            # 首次构建；或库被回滚/删事件导致游标越界，丢弃缓存重建
            self.replay_stats.full_builds += 1
            state, cursor = self.pack.GENESIS, 0  # type: ignore[attr-defined]
        else:
            state, cursor = cache.state, cache.cursor

        if cursor < head_seq:
            state = self._apply_range(state, cursor, head_seq)
            cursor = head_seq
            if cache is not None:
                self.replay_stats.incremental_reads += 1

        self._cache = _Cache(cursor=cursor, state=state)
        return state, head_seq

    def _apply_range(self, state: Any, since: int, upto: int) -> Any:
        """把 `(since, upto]` 的事件应用上去。

        R3 的落地：全程在局部变量上进行，**成功之后**才被 `_view` 发布到缓存。
        中途抛错时 `self._cache` 仍是上一个有效值——读操作失败不应该污染读缓存。
        """
        for event in self.store.iter_events(upto, since_seq=since):
            state = self.pack.apply(state, event)  # type: ignore[attr-defined]
            self.replay_stats.applies += 1
        return state

    def independent_state(self) -> Any:
        """从 genesis 全量重放，**不经过缓存**。校验与对账用。

        这里刻意不调用 `replay_from_genesis`，而是自己走一遍循环：
        它必须经过同一个 apply 计数点，否则「独立重放真的做了全量工作」这件事
        就无法被断言——而那正是缓存校验最容易自欺的地方（拿缓存冒充独立重放）。
        两者的一致性由 `tests/test_replay_cache.py` 的一条等式测试兜住。
        """
        state = self.pack.GENESIS  # type: ignore[attr-defined]
        for event in self.store.iter_events():
            state = self.pack.apply(state, event)  # type: ignore[attr-defined]
            self.replay_stats.applies += 1
        return state

    # ------------------------------------------------------------------ 写
    def propose(self, principal: Principal, proposal: Proposal) -> Verdict:
        """提交一份提案。**身份只从这里来，不从 proposal 里读。**"""
        state, head_seq = self._view()
        decision = self.gate.review(
            principal, proposal, state=state, store=self.store, head_seq=head_seq
        )
        return self._settle(principal, proposal, decision, state)

    def run_ticket(self, ticket_id: str, executor: Any) -> Verdict:
        """S4a：真的跑一次受控检查，再交给 S4b 判。

        成功、检查失败、执行超时都走这条路——执行器**只产出回执，不做判定**。
        否则「准入只有一个关卡」这句话就不成立了。
        """
        ticket = self.store.get_ticket(ticket_id)
        if ticket is None:
            return Verdict("rejected", "s4a", f"票据不存在：{ticket_id}", "")
        if not ticket.is_pending:
            return Verdict(
                "rejected", "s4a", f"票据已处理（status={ticket.status}）", ticket.proposal_id
            )

        spec = self.pack.PROPOSAL_SPECS.get(ticket.proposal_type)
        if spec is None:
            return self._abort_ticket(ticket, "s4a", f"提案类型已注销：{ticket.proposal_type!r}")

        # 先判陈旧再跑：世界已经往前走了，就不该再浪费一次沙箱执行
        state, _ = self._view()
        if state.version != ticket.based_on_version:
            return self._abort_ticket(
                ticket,
                "s4a",
                f"提案已陈旧：基线版本 {ticket.based_on_version}，当前 {state.version}",
                status="stale",
            )

        receipt = executor.run(ticket, bind_fields=spec.receipt_binds)
        return self.attach_receipt(ticket_id, receipt)

    def attach_receipt(self, ticket_id: str, receipt: Receipt) -> Verdict:
        """把回执交给一张待执行票据，走 S4a 绑定校验 + S4b 判定。

        W4 会用真实沙箱产出回执替换这里的测试发射器；
        但**绑定校验本身不该等到 W4**——回执可伪造这个攻击面现在就存在。
        """
        ticket = self.store.get_ticket(ticket_id)
        if ticket is None:
            return Verdict("rejected", "s4a", f"票据不存在：{ticket_id}", "")
        if not ticket.is_pending:
            return Verdict(
                "rejected", "s4a", f"票据已处理（status={ticket.status}）", ticket.proposal_id
            )

        spec = self.pack.PROPOSAL_SPECS.get(ticket.proposal_type)
        if spec is None:
            return self._abort_ticket(ticket, "s4a", f"提案类型已注销：{ticket.proposal_type!r}")

        # 与 propose 同理：状态与日志头必须成对取，否则影子推演的 seq 会错位
        state, head_seq = self._view()

        # 陈旧拒绝：ADR-003 —— 基于过期状态做出的判断不成立，哪怕它不与任何人冲突
        if state.version != ticket.based_on_version:
            return self._abort_ticket(
                ticket,
                "s4a",
                f"提案已陈旧：基线版本 {ticket.based_on_version}，当前 {state.version}",
                status="stale",
            )

        problem = _check_binding(spec, ticket, receipt, state)
        if problem is not None:
            # 绑定失败**不消耗票据**：见证人可以重交一份正确的回执。
            # 只有「陈旧」才真正终结这张票据——那是世界往前走了，不是这次回执写错了。
            # W2 未限制重交次数（见 docs/W2-acceptance.md 的已知限制）。
            return Verdict(
                "rejected",
                "s4a",
                problem,
                ticket.proposal_id,
                ticket_id=ticket.ticket_id,
            )

        staged = self.pack.expand(ticket.proposal_type, ticket.payload, head_seq)
        violation = self.gate._check_shadow(state, staged)  # noqa: SLF001 - 同层协作
        if violation is not None:
            return Verdict(
                "rejected",
                "s4b",
                violation,
                ticket.proposal_id,
                ticket_id=ticket.ticket_id,
            )

        admission = Admission(
            proposal_id=ticket.proposal_id,
            principal=ticket.principal,
            proposal_type=ticket.proposal_type,
            based_on_version=state.version,
            decided_at_seq=head_seq,
            layer="s4b",
            receipt_id=receipt.receipt_id,
        )
        events = self.store.commit(admission, staged)
        self._refresh_projections(events)
        self.store.resolve_ticket(
            ticket.ticket_id, "completed", self.store.head_seq(), receipt.receipt_id
        )
        self.store.resolve_proposal(
            ticket.proposal_id, "accepted", "s4b", "回执通过绑定校验"
        )
        return Verdict(
            "accepted",
            "s4b",
            "回执绑定通过，已提交",
            ticket.proposal_id,
            committed=tuple(event.event_id for event in events),
        )

    # ------------------------------------------------------------------ 投影回流（S7）
    def _refresh_projections(self, events: Any) -> None:
        """提交之后把每个投影追上去。

        R5：投影失败不连累提交；R4：失败必须可见——所以记进 `projection_errors`，
        而不是吞掉。
        """
        for projection in self.projections:
            try:
                projection.refresh(self.store, events)
            except Exception as exc:  # noqa: BLE001
                self.projection_errors.append(
                    f"{projection.name}: {type(exc).__name__}: {exc}"
                )

    # ------------------------------------------------------------------ 内部
    def _settle(
        self, principal: Principal, proposal: Proposal, decision: Decision, state: Any
    ) -> Verdict:
        verdict = decision.verdict

        if verdict.rejected:
            self._record(principal, proposal, verdict)
            return verdict

        if verdict.pending:
            assert decision.ticket is not None
            self._record(principal, proposal, verdict)
            self.store.create_ticket(decision.ticket)
            return verdict

        assert decision.admission is not None
        events = self.store.commit(decision.admission, decision.staged)
        self._refresh_projections(events)
        committed = tuple(event.event_id for event in events)
        final = replace(verdict, committed=committed)
        self._record(principal, proposal, final)
        return final

    def _record(self, principal: Principal, proposal: Proposal, verdict: Verdict) -> None:
        """留档，**包括被拒的**。只存成功日志的系统做不了安全分析。

        重复 proposal_id 的第二次尝试会被 S0 拒绝，此时第一次的记录已经存在，
        再插入会撞主键——那说明「这次重试被丢弃」，而不是系统错误。
        """
        try:
            self.store.record_proposal(
                proposal=proposal,
                principal_id=principal.id,
                status=verdict.status,
                layer=verdict.layer,
                reason=verdict.reason,
            )
        except DuplicateProposal:
            # 原始记录保留：审计关心的是「第一次」，不是「第 N 次重放」
            pass

    def _abort_ticket(
        self, ticket: Any, layer: str, reason: str, *, status: str = "abandoned"
    ) -> Verdict:
        self.store.resolve_ticket(
            ticket.ticket_id, status, self.store.head_seq(), None
        )
        self.store.resolve_proposal(ticket.proposal_id, "rejected", layer, reason)
        return Verdict("rejected", layer, reason, ticket.proposal_id, ticket_id=ticket.ticket_id)


def _check_binding(spec: Any, ticket: Any, receipt: Receipt, state: Any) -> str | None:
    """回执必须是为**这件事**作证的。

    三重绑定在 W4 里是（基线 / 补丁 / 环境），在 ledger 里是（账户 / 金额 / 见证人）——
    形状相同，只是字段名换了。
    """
    if receipt.kind != spec.receipt_kind:
        return f"回执类型不符：需要 {spec.receipt_kind!r}，得到 {receipt.kind!r}"
    if receipt.status != "pass":
        return f"回执状态为 {receipt.status!r}，只有 pass 才能放行"
    if receipt.baseline_version is None:
        # 没有基线的回执无法证明它跑在这个提案的前提上——等同于没有回执
        return "回执缺少基线绑定（baseline_version）"
    if receipt.baseline_version != ticket.based_on_version:
        return (
            f"回执的基线 {receipt.baseline_version} 与提案的 {ticket.based_on_version} 不符"
        )
    if spec.derive_binds is not None:
        # 期望值由领域包从 (载荷, 基线状态) 推导——回执必须对上推导出来的那一份
        expected_binds = dict(spec.derive_binds(ticket.payload, state))
    else:
        expected_binds = {field: ticket.payload.get(field) for field in spec.receipt_binds}

    for field in spec.receipt_binds:
        expected = expected_binds.get(field)
        actual = receipt.binds.get(field)
        if expected != actual:
            return f"回执绑定字段 {field!r} 不符：期望 {expected!r}，回执 {actual!r}"
    return None
