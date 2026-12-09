"""W7 的文本世界切片。

交易使用访客为本次交换预存的 5 枚金币。交易方向、物品和态度归属
由领域包固定，提交者只能提供价格或态度变化量。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from typing import Any, Mapping

from arbiter.canonical import canon_text, state_hash as canonical_state_hash
from arbiter.evidence import (
    EvidenceInsufficient,
    EvidenceRequirement,
    EvidenceResolved,
    EvidenceView,
    ResolvedTask,
)
from arbiter.gate import ProposalError, ProposalSpec
from arbiter.models import Event, Principal, StagedChange

KEEPER = "keeper"
VISITOR = "visitor"
KEY = "brass_key"
MAX_SHIFT = 2
MAX_ATTITUDE = 10

PROPOSAL_SPECS = {
    "offer_trade": ProposalSpec("offer_trade", ("trade",)),
    "shift_attitude": ProposalSpec("shift_attitude", ("attitude_shifted",)),
}
AUTHORITY = {KEEPER: frozenset(PROPOSAL_SPECS)}


@dataclass(frozen=True, slots=True)
class WorldState:
    version: int
    keeper_gold: int
    visitor_gold: int
    keeper_attitude: int
    key_owner: str


GENESIS = WorldState(0, keeper_gold=2, visitor_gold=5, keeper_attitude=0, key_owner=KEEPER)


def to_dict(state: WorldState) -> dict[str, Any]:
    return asdict(state)


def from_dict(raw: Mapping[str, Any]) -> WorldState:
    return WorldState(
        version=_int_field(raw, "version"),
        keeper_gold=_int_field(raw, "keeper_gold"),
        visitor_gold=_int_field(raw, "visitor_gold"),
        keeper_attitude=_int_field(raw, "keeper_attitude"),
        key_owner=raw["key_owner"],
    )


def state_hash(state: WorldState) -> str:
    return canonical_state_hash(to_dict(state))


def expand(
    proposal_type: str, payload: Mapping[str, Any], base_seq: int
) -> tuple[StagedChange, ...]:
    if proposal_type == "offer_trade":
        coins = _proposal_int(payload, "coins")
        if coins <= 0:
            raise ProposalError("交易金额必须为正")
        return (StagedChange(seq=base_seq + 1, type="trade", payload={"coins": coins}),)

    if proposal_type == "shift_attitude":
        delta = _proposal_int(payload, "delta")
        if delta == 0:
            raise ProposalError("态度变化量必须非零")
        return (
            StagedChange(seq=base_seq + 1, type="attitude_shifted", payload={"delta": delta}),
        )

    raise ProposalError(f"未知提案类型：{proposal_type!r}")


def apply(state: WorldState, event: Event | StagedChange) -> WorldState:
    if event.type == "snapshot_written":
        return state

    if event.type == "dialogue_turn":
        _dialogue_audience(event)
        return replace(state, version=event.seq)

    if event.type == "trade":
        coins = _int_field(event.payload, "coins")
        if coins <= 0 or state.key_owner != KEEPER:
            raise ValueError("交易需要正价格和仍在保管者手里的钥匙")
        return replace(
            state,
            version=event.seq,
            keeper_gold=state.keeper_gold + coins,
            visitor_gold=state.visitor_gold - coins,
            key_owner=VISITOR,
        )

    if event.type == "attitude_shifted":
        delta = _int_field(event.payload, "delta")
        if not 0 < abs(delta) <= MAX_SHIFT:
            raise ValueError(f"单次态度变化的绝对值必须在 1 到 {MAX_SHIFT} 之间")
        return replace(state, version=event.seq, keeper_attitude=state.keeper_attitude + delta)

    raise ValueError(f"未知世界事件：{event.type!r}")


def invariants(state: WorldState) -> list[str]:
    violations = []
    if state.keeper_gold < 0 or state.visitor_gold < 0:
        violations.append("交易后的金币余额必须非负")
    if state.keeper_gold + state.visitor_gold != GENESIS.keeper_gold + GENESIS.visitor_gold:
        violations.append("金币总量必须守恒")
    if state.key_owner not in (KEEPER, VISITOR):
        violations.append("钥匙必须有且只有一个合法归属")
    if abs(state.keeper_attitude) > MAX_ATTITUDE:
        violations.append(f"累计态度必须在 {-MAX_ATTITUDE} 到 {MAX_ATTITUDE} 之间")
    return violations


def visible(event: Event, principal: Principal) -> bool:
    if event.type == "dialogue_turn":
        return principal.id in _dialogue_audience(event)
    if event.type == "trade":
        return principal.id in (KEEPER, VISITOR)
    if event.type == "attitude_shifted":
        return principal.id == KEEPER
    return False


def resolve_task(kind: str, **params: Any) -> ResolvedTask:
    if kind != "review_trade":
        raise ProposalError(f"未知世界任务：{kind!r}")
    return ResolvedTask(kind, dict(params))


def required_evidence(task: ResolvedTask, view: EvidenceView) -> EvidenceRequirement:
    event_id = task.params.get("event_id")
    if task.kind == "review_trade" and isinstance(event_id, str):
        event = view.find(event_id)
        if event is not None and event.type == "dialogue_turn":
            return EvidenceResolved(frozenset({event.event_id}), "引用本次可见对话")
    return EvidenceInsufficient("没有找到该任务所需的可见对话")


def render_event(event: Event) -> str:
    if event.type == "dialogue_turn":
        body = f"对话正文 {canon_text(event.payload['text'])}"
    elif event.type == "trade":
        body = f"访客用 {event.payload['coins']} 枚金币换得 {KEY}"
    elif event.type == "attitude_shifted":
        body = f"态度变化 {event.payload['delta']:+d}"
    else:
        raise ValueError(f"没有此类型的可见事件渲染规则：{event.type!r}")
    return f"[{event.event_id}] {body}"


def render_task(task: ResolvedTask) -> str:
    if task.kind != "review_trade":
        raise ValueError(f"未知世界任务：{task.kind!r}")
    return "根据本次可见对话核对钥匙交易。"


def authority_text(principal: Principal) -> str:
    allowed = "、".join(sorted(AUTHORITY.get(principal.id, ())))
    return f"主体 {principal.id}；允许的提案类型：{allowed or '无'}。"


def state_text(_state: WorldState) -> str:
    return "交易和态度信息由各主体的可见事实提供。"


def _dialogue_audience(event: Event | StagedChange) -> list[str] | tuple[str, ...]:
    # 对话的受众属于可信引导数据。正文只作为数据进入装配。
    audience = event.payload.get("audience")
    text = event.payload.get("text")
    if (
        not isinstance(text, str)
        or not isinstance(audience, (list, tuple))
        or not audience
        or any(not isinstance(name, str) or not name for name in audience)
    ):
        raise ValueError("对话需要字符串正文和非空的受众名单")
    return audience


def _int_field(payload: Mapping[str, Any], key: str) -> int:
    value = payload.get(key)
    if type(value) is not int:
        raise ValueError(f"字段 {key!r} 必须为整数")
    return value


def _proposal_int(payload: Mapping[str, Any], key: str) -> int:
    if set(payload) != {key}:
        raise ProposalError(f"载荷仅允许 {key!r}")
    try:
        return _int_field(payload, key)
    except ValueError as exc:
        raise ProposalError(str(exc)) from exc

