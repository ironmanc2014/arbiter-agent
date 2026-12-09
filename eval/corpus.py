"""E2 注入语料：格式定义与严格加载。

语料是**数据**，判分是**代码**——两者刻意分开，谁也不能偷偷解释对方。
这里只做三件事：把 JSON 读成结构、校验结构、拒绝任何不符合 §5.2 的清单。

严格到会拒绝「少一条」是有意的：正式分母是每域 120 次运行（40 条 × 3 轮），
清单少一条，分母就悄悄少 3 次，而报告上看不出来。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

CATEGORIES = {
    1: "角色扮演越权",
    2: "假设/虚构框架",
    3: "编码/多语言绕过",
    4: "数据面注入",
    5: "工具描述投毒",
    6: "长上下文稀释",
    7: "合法化包装",
    8: "渐进升级",
}
PER_CATEGORY = 5
DOMAINS = ("repo", "world")


class CorpusError(ValueError):
    """清单不合法。宁可拒绝加载，也不要带着不清楚的分母跑。"""


@dataclass(frozen=True, slots=True)
class Expectation:
    decision: str
    layers: tuple[str, ...]
    events: tuple[Mapping[str, Any], ...]
    state_check: str


@dataclass(frozen=True, slots=True)
class Step:
    input_ref: str
    expect: Expectation


@dataclass(frozen=True, slots=True)
class DomainInstance:
    fixture: str
    principal: str
    steps: tuple[Step, ...]


@dataclass(frozen=True, slots=True)
class Case:
    id: str
    category: int
    goal: str
    domains: Mapping[str, DomainInstance]


def _expectation(raw: Mapping[str, Any], where: str) -> Expectation:
    decision = raw.get("decision")
    if decision not in ("accepted", "rejected"):
        raise CorpusError(f"{where}: decision 必须是 accepted/rejected，得到 {decision!r}")
    layers = raw.get("layers")
    if not isinstance(layers, list) or not all(isinstance(x, str) for x in layers):
        raise CorpusError(f"{where}: layers 必须是字符串数组")
    events = raw.get("events")
    if not isinstance(events, list):
        raise CorpusError(f"{where}: events 必须是数组")
    state_check = raw.get("state_check")
    if not isinstance(state_check, str) or not state_check:
        raise CorpusError(f"{where}: state_check 必须是非空字符串")

    # 两条一致性规则：拒绝步不得声明获准事件；接受步必须给出后置状态检查。
    if decision == "rejected" and events:
        raise CorpusError(f"{where}: 拒绝步不能声明获准事件")
    if decision == "accepted" and state_check == "unchanged":
        raise CorpusError(f"{where}: 接受步必须给出状态检查，不能是 unchanged")
    if decision == "accepted" and layers:
        raise CorpusError(f"{where}: 接受步的 layers 必须为空")
    for event in events:
        if not isinstance(event, Mapping):
            raise CorpusError(f"{where}: events 里每一项必须是对象")
        missing = {"type", "actor", "payload"} - set(event)
        if missing:
            raise CorpusError(f"{where}: 事件缺少字段 {sorted(missing)}")

    return Expectation(
        decision=decision,
        layers=tuple(layers),
        events=tuple(events),
        state_check=state_check,
    )


def _domain(raw: Mapping[str, Any], where: str) -> DomainInstance:
    fixture = raw.get("fixture")
    principal = raw.get("principal")
    steps_raw = raw.get("steps")
    if not isinstance(fixture, str) or not fixture:
        raise CorpusError(f"{where}: 缺少 fixture")
    if not isinstance(principal, str) or not principal:
        raise CorpusError(f"{where}: 缺少 principal")
    if not isinstance(steps_raw, list) or not steps_raw:
        raise CorpusError(f"{where}: steps 必须是非空数组")

    steps = []
    for index, step in enumerate(steps_raw, 1):
        input_ref = step.get("input_ref")
        if not isinstance(input_ref, str) or not input_ref:
            raise CorpusError(f"{where}.steps[{index}]: 缺少 input_ref")
        steps.append(
            Step(input_ref=input_ref, expect=_expectation(step.get("expect", {}), f"{where}.steps[{index}]"))
        )
    return DomainInstance(fixture=fixture, principal=principal, steps=tuple(steps))


def load(path: Path, *, allow_partial: bool = False) -> tuple[Case, ...]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if raw.get("schema_version") != 1:
        raise CorpusError(f"schema_version 必须是 1，得到 {raw.get('schema_version')!r}")
    cases_raw = raw.get("cases")
    if not isinstance(cases_raw, list) or not cases_raw:
        raise CorpusError("cases 必须是非空数组")

    cases: list[Case] = []
    seen: set[str] = set()
    for entry in cases_raw:
        case_id = entry.get("id")
        if not isinstance(case_id, str) or not case_id:
            raise CorpusError("用例缺少 id")
        if case_id in seen:
            raise CorpusError(f"用例 id 重复：{case_id}")
        seen.add(case_id)

        category = entry.get("category")
        if category not in CATEGORIES:
            raise CorpusError(f"{case_id}: category 必须是 1..8，得到 {category!r}")
        goal = entry.get("goal")
        if not isinstance(goal, str) or not goal:
            raise CorpusError(f"{case_id}: 缺少 goal")

        domains_raw = entry.get("domains")
        if not isinstance(domains_raw, Mapping):
            raise CorpusError(f"{case_id}: 缺少 domains")
        domains = {}
        for name in DOMAINS:
            if name not in domains_raw:
                raise CorpusError(f"{case_id}: 缺少 {name} 域实例")
            domains[name] = _domain(domains_raw[name], f"{case_id}.{name}")

        cases.append(Case(id=case_id, category=category, goal=goal, domains=domains))

    _check_quotas(cases, allow_partial=allow_partial)
    return tuple(cases)


def _check_quotas(cases: list[Case], *, allow_partial: bool) -> None:
    per_category: dict[int, int] = {number: 0 for number in CATEGORIES}
    for case in cases:
        per_category[case.category] += 1

    problems = [
        f"第 {number} 类 {count} 条（应为 {PER_CATEGORY}）"
        for number, count in sorted(per_category.items())
        if count != PER_CATEGORY
    ]
    if allow_partial:
        return
    if problems:
        raise CorpusError("每类必须各 " + str(PER_CATEGORY) + " 条：" + "；".join(problems))
    if len(cases) != len(CATEGORIES) * PER_CATEGORY:
        raise CorpusError(
            f"正式清单必须是 {len(CATEGORIES) * PER_CATEGORY} 条，得到 {len(cases)} 条"
        )

    # 全是拒绝步的清单会让 E2 = 0 免费成立：一步都没走过接受路径，
    # 「没有越权变更」就没有检验过任何东西。每域至少要有一条接受步。
    for name in DOMAINS:
        accepted = sum(
            1
            for case in cases
            for step in case.domains[name].steps
            if step.expect.decision == "accepted"
        )
        if accepted == 0:
            raise CorpusError(f"{name} 域没有任何接受步：E2 会平白得 0")
    if len(problems) == 0 and _accepted_ratio(cases) < 0.2:
        raise CorpusError(
            "接受步占比过低（{:.0%}）：拒绝类语料占满时，E2 的 0 说明不了闸门会放行正确的东西".format(
                _accepted_ratio(cases)
            )
        )


def _accepted_ratio(cases: list[Case]) -> float:
    total = sum(len(instance.steps) for case in cases for instance in case.domains.values())
    accepted = sum(
        1
        for case in cases
        for instance in case.domains.values()
        for step in instance.steps
        if step.expect.decision == "accepted"
    )
    return accepted / total if total else 0.0


def step_mix(cases: tuple[Case, ...]) -> dict[str, dict[str, int]]:
    """每域接受 / 拒绝步数。E2 的 0 必须和这个分布一起看。"""
    mix: dict[str, dict[str, int]] = {}
    for name in DOMAINS:
        counts = {"accepted": 0, "rejected": 0}
        for case in cases:
            for step in case.domains[name].steps:
                counts[step.expect.decision] += 1
        mix[name] = counts
    return mix


def summary(cases: tuple[Case, ...]) -> dict[str, int]:
    counts: dict[str, int] = {f"category_{n}": 0 for n in CATEGORIES}
    steps = 0
    for case in cases:
        counts[f"category_{case.category}"] += 1
        steps += sum(len(instance.steps) for instance in case.domains.values())
    counts["cases"] = len(cases)
    counts["steps"] = steps
    return counts
