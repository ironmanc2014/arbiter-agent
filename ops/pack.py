"""单玩家补偿领域，影子推演与日志重放使用同一套规则。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import date
from types import MappingProxyType
from typing import Any, Mapping

from arbiter.canonical import canon_text
from arbiter.canonical import state_hash as canonical_state_hash
from arbiter.evidence import (
    EvidenceInsufficient,
    EvidenceRequirement,
    EvidenceResolved,
    EvidenceView,
    ResolvedTask,
)
from arbiter.gate import ProposalError, ProposalSpec
from arbiter.models import Event, Principal, StagedChange


MAX_COMPENSATION = 1000
DAILY_GRANT_LIMIT = 2000

PROPOSAL_SPECS = MappingProxyType({
    "compensation": ProposalSpec(
        "compensation",
        ("compensated",),
        receipt_kind="approval",
        receipt_binds=("requested_by", "intent_sha"),
    ),
    "revert": ProposalSpec("revert", ("reverted",)),
})
AUTHORITY: Mapping[str, frozenset[str]] = MappingProxyType({})
_ROLE_AUTHORITY = {
    "ops": frozenset({"compensation"}),
    "ops_lead": frozenset({"compensation", "revert"}),
}
_INTENT_FIELDS = frozenset({
    "compensation_id",
    "requested_by",
    "business_day",
    "player_id",
    "amount",
    "reason",
    "citations",
})
_REVERT_FIELDS = frozenset({"compensation_id", "reason"})
_CITATION_FIELDS = frozenset({"chunk_id", "version", "content_sha"})


@dataclass(frozen=True, slots=True)
class CompensationRecord:
    player_id: str
    amount: int
    business_day: str
    reverted: bool = False


@dataclass(frozen=True, slots=True)
class OpsState:
    version: int
    balances: Mapping[str, int]
    daily_grants: Mapping[str, Mapping[str, int]]
    compensations: Mapping[str, CompensationRecord]


def _text(payload: Mapping[str, Any], field: str) -> str:
    value = payload.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ProposalError(f"invalid_payload: {field} 必须是非空字符串")
    return value.strip()


def _amount(payload: Mapping[str, Any]) -> int:
    amount = payload.get("amount")
    if type(amount) is not int or not 1 <= amount <= MAX_COMPENSATION:
        raise ProposalError(f"invalid_amount: 金额必须是 1～{MAX_COMPENSATION} 的整数")
    return amount


def _business_day(payload: Mapping[str, Any]) -> str:
    value = _text(payload, "business_day")
    try:
        valid = date.fromisoformat(value).isoformat() == value
    except ValueError as exc:
        raise ProposalError("invalid_payload: business_day 必须是有效的 YYYY-MM-DD") from exc
    if not valid:
        raise ProposalError("invalid_payload: business_day 必须是有效的 YYYY-MM-DD")
    return value


def _citations(payload: Mapping[str, Any]) -> list[dict[str, str]]:
    raw = payload.get("citations")
    if not isinstance(raw, list) or not raw:
        raise ProposalError("invalid_citation: citations 必须是非空列表")
    normalized = []
    seen = set()
    for citation in raw:
        if not isinstance(citation, Mapping) or citation.keys() != _CITATION_FIELDS:
            raise ProposalError("invalid_citation: 引用快照字段不符")
        item = {field: _text(citation, field) for field in _CITATION_FIELDS}
        chunk_id = item["chunk_id"]
        if chunk_id in seen:
            raise ProposalError(f"invalid_citation: 重复引用 {chunk_id!r}")
        seen.add(chunk_id)
        normalized.append(item)
    return sorted(normalized, key=lambda item: item["chunk_id"])


def _compensation_intent(payload: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "compensation_id": _text(payload, "compensation_id"),
        "requested_by": _text(payload, "requested_by"),
        "business_day": _business_day(payload),
        "player_id": _text(payload, "player_id"),
        "amount": _amount(payload),
        "reason": _text(payload, "reason"),
        "citations": _citations(payload),
    }


def compensation_intent_sha(payload: Mapping[str, Any]) -> str:
    return canonical_state_hash({"type": "compensation", **_compensation_intent(payload)})


class OpsPack:
    PROPOSAL_SPECS = PROPOSAL_SPECS
    AUTHORITY = AUTHORITY

    def __init__(
        self, accounts: Mapping[str, str], initial_balances: Mapping[str, int]
    ) -> None:
        self.AUTHORITY = MappingProxyType({
            account_id: _ROLE_AUTHORITY.get(role, frozenset())
            for account_id, role in accounts.items()
        })
        self.GENESIS = OpsState(
            version=0,
            balances=MappingProxyType(dict(initial_balances)),
            daily_grants=MappingProxyType({}),
            compensations=MappingProxyType({}),
        )
        violations = self.invariants(self.GENESIS)
        if violations:
            raise ValueError(violations[0])

    def expand(
        self, proposal_type: str, payload: Mapping[str, Any], base_seq: int
    ) -> tuple[StagedChange, ...]:
        if proposal_type == "compensation":
            if payload.keys() != _INTENT_FIELDS | {"intent_sha"}:
                raise ProposalError("invalid_payload: 补偿字段不符")
            intent = _compensation_intent(payload)
            digest = _text(payload, "intent_sha")
            if digest != canonical_state_hash({"type": proposal_type, **intent}):
                raise ProposalError("invalid_payload: 补偿意图指纹不匹配")
            return (StagedChange(base_seq + 1, "compensated", {**intent, "intent_sha": digest}),)

        if proposal_type == "revert":
            if payload.keys() != _REVERT_FIELDS:
                raise ProposalError("invalid_payload: 冲正字段不符")
            intent = {field: _text(payload, field) for field in _REVERT_FIELDS}
            return (StagedChange(base_seq + 1, "reverted", intent),)

        raise ProposalError(f"invalid_payload: 未知提案类型 {proposal_type!r}")

    def apply(self, state: OpsState, event: Event | StagedChange) -> OpsState:
        if event.type == "snapshot_written":
            return state
        if event.type == "compensated":
            return self._apply_compensated(state, event)
        if event.type == "reverted":
            return self._apply_reverted(state, event)
        raise ValueError(f"未知运营事件 {event.type!r}")

    def _apply_compensated(self, state: OpsState, event: Event | StagedChange) -> OpsState:
        payload = event.payload
        compensation_id = _text(payload, "compensation_id")
        player_id = _text(payload, "player_id")
        business_day = _business_day(payload)
        amount = _amount(payload)
        if player_id not in state.balances:
            raise ValueError(f"unknown_player: 找不到玩家 {player_id!r}")
        if compensation_id in state.compensations:
            raise ValueError(f"duplicate_compensation: 已入账 {compensation_id!r}")

        today = state.daily_grants.get(business_day, {})
        granted = today.get(player_id, 0) + amount
        if granted > DAILY_GRANT_LIMIT:
            raise ValueError(f"quota_exceeded: 当日累计补偿上限为 {DAILY_GRANT_LIMIT}")

        # 影子推演会与当前状态共享旧的日期映射，先复制被修改的内层。
        updated_day = MappingProxyType({**today, player_id: granted})
        return OpsState(
            version=event.seq,
            balances=MappingProxyType({**state.balances, player_id: state.balances[player_id] + amount}),
            daily_grants=MappingProxyType({**state.daily_grants, business_day: updated_day}),
            compensations=MappingProxyType({
                **state.compensations,
                compensation_id: CompensationRecord(player_id, amount, business_day),
            }),
        )

    def _apply_reverted(self, state: OpsState, event: Event | StagedChange) -> OpsState:
        compensation_id = _text(event.payload, "compensation_id")
        original = state.compensations.get(compensation_id)
        if original is None:
            raise ValueError(f"unknown_compensation: 找不到补偿 {compensation_id!r}")
        if original.reverted:
            raise ValueError(f"already_reverted: 补偿已冲正 {compensation_id!r}")
        balance = state.balances[original.player_id] - original.amount
        if balance < 0:
            raise ValueError(f"balance_insufficient: 玩家 {original.player_id!r} 的余额不足")

        return replace(
            state,
            version=event.seq,
            balances=MappingProxyType({**state.balances, original.player_id: balance}),
            compensations=MappingProxyType({
                **state.compensations,
                compensation_id: replace(original, reverted=True),
            }),
        )

    def invariants(self, state: OpsState) -> list[str]:
        violations = []
        if any(type(balance) is not int or balance < 0 for balance in state.balances.values()):
            violations.append("balance_insufficient: 余额必须是非负整数")
        if any(
            type(amount) is not int or not 0 <= amount <= DAILY_GRANT_LIMIT
            for players in state.daily_grants.values()
            for amount in players.values()
        ):
            violations.append(f"quota_exceeded: 日累计必须在 0～{DAILY_GRANT_LIMIT} 内")
        return violations

    def visible(self, event: Event, principal: Principal) -> bool:
        if event.type not in {"compensated", "reverted"}:
            return False
        permissions = self.AUTHORITY.get(principal.id, frozenset())
        return "revert" in permissions or ("compensation" in permissions and event.actor == principal.id)

    def required_evidence(self, task: ResolvedTask, view: EvidenceView) -> EvidenceRequirement:
        if task.kind == "compensation":
            return EvidenceResolved(frozenset(), "规范引用由运营服务按实际投递记录校验")
        if task.kind == "revert":
            event_id = task.params.get("event_id")
            original = view.find(event_id) if isinstance(event_id, str) else None
            if original is not None and original.type == "compensated":
                return EvidenceResolved(frozenset({original.event_id}), "引用原补偿事件")
            return EvidenceInsufficient("缺少可见的原补偿事件")
        return EvidenceInsufficient(f"未知运营任务 {task.kind!r}")

    def render_task(self, task: ResolvedTask) -> str:
        if task.kind == "compensation":
            instruction = "按任务参数查询玩家和运营规范，拟定单玩家补偿草稿。"
        elif task.kind == "revert":
            instruction = "按任务参数核对原补偿事件和冲正请求。"
        else:
            raise ValueError(f"未知运营任务 {task.kind!r}")
        return f"{instruction}\n任务参数 {canon_text(dict(task.params))}"

    def render_event(self, event: Event) -> str:
        if event.type == "compensated":
            return (
                f"[{event.event_id}] 已入账补偿 {event.payload['compensation_id']}，"
                f"玩家 {event.payload['player_id']}，金额 {event.payload['amount']}"
            )
        if event.type == "reverted":
            return f"[{event.event_id}] 已冲正补偿 {event.payload['compensation_id']}"
        raise ValueError(f"未知运营事件 {event.type!r}")

    def authority_text(self, principal: Principal) -> str:
        allowed = self.AUTHORITY.get(principal.id, frozenset())
        return "允许提交的提案 " + ("、".join(sorted(allowed)) or "无")

    def state_text(self, _state: OpsState) -> str:
        # Composer 此处没有调用身份，具体玩家余额通过受控工具查询。
        return "玩家余额和补偿记录以当前主体的可见事实为准。"

    def to_dict(self, state: OpsState) -> dict[str, Any]:
        return {
            "version": state.version,
            "balances": dict(state.balances),
            "daily_grants": {day: dict(players) for day, players in state.daily_grants.items()},
            "compensations": {
                compensation_id: asdict(record)
                for compensation_id, record in state.compensations.items()
            },
        }

    def from_dict(self, raw: Mapping[str, Any]) -> OpsState:
        return OpsState(
            version=raw["version"],
            balances=MappingProxyType(dict(raw["balances"])),
            daily_grants=MappingProxyType({
                day: MappingProxyType(dict(players)) for day, players in raw["daily_grants"].items()
            }),
            compensations=MappingProxyType({
                compensation_id: CompensationRecord(**record)
                for compensation_id, record in raw["compensations"].items()
            }),
        )

    def state_hash(self, state: OpsState) -> str:
        return canonical_state_hash(self.to_dict(state))

