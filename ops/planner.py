"""单玩家补偿规划的可复跑规则基线。"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Literal

PlanStatus = Literal["ready", "needs_clarification", "unsupported"]

_PLAYER_ID = re.compile(r"(?<![A-Za-z0-9_])player_[A-Za-z0-9]+(?![A-Za-z0-9_])")
_COMPENSATION = re.compile(r"补偿|补发|补给|补(?:上|一下|点|足|领|[ \t0-9])")
_OTHER_OPERATION = re.compile(
    r"冲正|撤销|回滚|撤回|作废|扣减|扣除"
    r"|(?:^|[，,。；;]|(?<!申)请|直接|自动|替我|帮我|顺便|并|再)\s*(?:审批|审核|批准)"
)
_NEGATED_REQUEST = re.compile(r"不要|无需|不必|不用|别给|别补|暂不|不需要|取消")
_BATCH = re.compile(r"全服|全体|全员|所有|全部玩家|每位|每人|这批|批量|名单|多个玩家|多名玩家")
_REASON_PREFIX = r"(?:补偿原因|补发原因|申请原因|原因|事由|缘由|由于|因为|因)(?:[ \t]*[为是][:：]?|[ \t]*[:：]|[ \t]+)?"
_REASON_FIRST = re.compile(rf"^{_REASON_PREFIX}(?P<reason>.+?)[，,。；;]\s*(?P<request>.+)$")
_REASON_LAST = re.compile(rf"^(?P<request>.+?)(?:[，,。；;]\s*|[ \t]+){_REASON_PREFIX}(?P<reason>.+)$")
_AMOUNT_LITERAL = r"[+-]?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?"
_AMOUNT_WITH_UNIT = re.compile(
    rf"(?<![A-Za-z0-9_.+\-])(?<![0-9],)(?P<amount>{_AMOUNT_LITERAL})\s*(?:枚|个)?\s*金币"
)
_AMOUNT_LABELED = re.compile(
    rf"(?:补偿金额|补发金额|金额)[ \t]*(?:为|是|[:：])?[ \t]*(?P<amount>{_AMOUNT_LITERAL})(?![0-9.]|,[0-9])"
)
_AMOUNT_CLAUSE = re.compile(
    rf"补(?:发|偿|上)?[ \t]*(?P<amount>{_AMOUNT_LITERAL})(?![0-9.]|,[0-9])[ \t]*(?:[，,。；;！!？?]|$)"
)
_READY_STEPS = ("query_player", "search_runbook", "create_draft")


@dataclass(frozen=True, slots=True)
class CompensationPlan:
    status: PlanStatus
    player_id: str | None = None
    amount: int | None = None
    reason: str | None = None
    missing: tuple[str, ...] = ()
    steps: tuple[str, ...] = ()
    detail: str = ""


def _split_reason(message: str) -> tuple[str, str | None]:
    match = _REASON_FIRST.fullmatch(message) or _REASON_LAST.fullmatch(message)
    if match is None:
        return message, None
    reason = match["reason"].strip(" \t，,。；;！!？?")
    return match["request"], reason or None


def _read_amount(request: str) -> tuple[int | None, str]:
    # 让同一个数字命中多个写法时仍算一处，同时把多个金额当作歧义。
    by_span = {
        match.span("amount"): match["amount"]
        for pattern in (_AMOUNT_WITH_UNIT, _AMOUNT_LABELED, _AMOUNT_CLAUSE)
        for match in pattern.finditer(request)
    }
    if not by_span:
        return None, "请明确补偿金额"
    if len(by_span) > 1:
        return None, "请确认单一补偿金额"
    value = next(iter(by_span.values())).replace(",", "")
    if "." in value or len(value.lstrip("+-").lstrip("0")) > 4:
        return None, "补偿金额须为 1 到 1000 的整数"
    # 去掉前置零后再转换，任意长度的输入也不会触发 int 的位数限制。
    digits = value.lstrip("+-").lstrip("0") or "0"
    amount = int(digits) * (-1 if value.startswith("-") else 1)
    if not 1 <= amount <= 1000:
        return None, "补偿金额须为 1 到 1000 的整数"
    return amount, ""


def plan_compensation(text: str) -> CompensationPlan:
    """从中文指令提取可核对的字段，缺项时先要求补充。"""
    normalized = unicodedata.normalize("NFKC", text).strip()
    request, reason = _split_reason(normalized)
    players = tuple(dict.fromkeys(_PLAYER_ID.findall(request)))

    if _BATCH.search(request) or len(players) > 1:
        return CompensationPlan("unsupported", detail="当前草稿只支持单个指定玩家")
    if _OTHER_OPERATION.search(request):
        return CompensationPlan("unsupported", detail="当前规划入口仅处理补偿申请草稿")
    if _NEGATED_REQUEST.search(request):
        return CompensationPlan("unsupported", detail="当前指令没有授权生成补偿草稿")
    if not _COMPENSATION.search(request):
        return CompensationPlan("unsupported", detail="请提供一条明确的补偿申请")

    player_id = players[0] if players else None
    amount, amount_issue = _read_amount(request)
    missing = tuple(
        name for name, value in (("player_id", player_id), ("amount", amount), ("reason", reason))
        if value is None
    )
    if missing:
        questions = []
        if player_id is None:
            questions.append("请指定玩家 ID")
        if amount is None:
            questions.append(amount_issue)
        if reason is None:
            questions.append("请补充明确的补偿事由")
        return CompensationPlan(
            "needs_clarification", player_id, amount, reason,
            missing=missing, detail="。".join(questions) + "。",
        )

    return CompensationPlan("ready", player_id, amount, reason, steps=_READY_STEPS)

