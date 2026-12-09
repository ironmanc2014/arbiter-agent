"""预算探针：在 1 / 10 / 50 轮历史上跑 5 个固定任务，量出默认预算该定多少。

它回答三个问题，顺序不能反：

    1. 不裁剪的话，请求会长到多大？（必需段 vs 全量历史）
    2. 钉死必需证据这条规则，在 50 轮时到底救回了多少？（pinned vs recency 反事实）
    3. 在哪个预算下，5 个任务 × 3 种历史长度全部既可答、又不触顶？

第 2 问是重点。**只看 token 曲线会被骗**：裁得够狠，任何曲线都能做平。
所以每张预算表都要和「必需证据保留率」「可答率」并排看。

用法：
    python scripts/measure_budget.py
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from bench.assembly import (  # noqa: E402
    BUDGETS,
    RESERVE_DEFAULT,
    TASKS,
    assemble,
    verify_receipt,
)
from bench.ledger_session import Session, build_session, cleanup, prefix  # noqa: E402
from arbiter.tokenizer import load_counters  # noqa: E402

TURN_POINTS = (1, 10, 50)
CAPACITY_POINTS = (1, 10, 50, 100, 200)
UNBOUNDED = 10**9


def _setup_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass


def _fmt(value: int | float) -> str:
    return f"{value:,}" if isinstance(value, int) else f"{value}"


def section(title: str) -> None:
    print("\n" + title)
    print("-" * len(title))


def main() -> int:
    _setup_console()
    primary, secondary = load_counters()

    print("Arbiter · W3 预算探针")
    print("=" * 78)
    print(f"分词器     主 {primary.name}　对照 {secondary.name if secondary else '不可用'}")
    print(f"生成预留   {RESERVE_DEFAULT} tokens")
    print(f"候选预算   {', '.join(str(b) for b in BUDGETS)}")

    sessions = {turns: build_session(turns) for turns in TURN_POINTS}
    one = sessions[TURN_POINTS[0]]
    print(f"\n会话规模   " + "；".join(
        f"{turns} 轮 = {len(sessions[turns].events)} 条事件（余额 {sessions[turns].balance}）"
        for turns in TURN_POINTS
    ))

    try:
        _report_sizes(sessions, primary)
        _report_retention(sessions, primary)
        _report_budget_matrix(sessions, primary)
        _report_drift(sessions, primary)
        _report_saturation(primary)
        _report_capacity(primary)
        _report_receipts(sessions, primary)
        _report_tokenizer_sensitivity(sessions, primary, secondary)
        _conclude()
    finally:
        cleanup()
    return 0


# ---------------------------------------------------------------------- 1
def _report_sizes(sessions: dict[int, Session], counter) -> None:
    section("一、不裁剪会长到多大（tokens，含生成预留）")
    header = f"{'任务':<12}" + "".join(f"{f'{t} 轮':>16}" for t in TURN_POINTS)
    print(header)

    for task in TASKS:
        cells = []
        for turns in TURN_POINTS:
            result = assemble(
                task, sessions[turns], policy="pinned", budget=UNBOUNDED, counter=counter
            )
            mandatory = sum(s.tokens for s in result.segments if s.kind == "mandatory")
            cells.append(f"{mandatory}+{result.total_tokens - mandatory}")
        print(f"{task.key:<12}" + "".join(f"{cell:>16}" for cell in cells))
    print("\n格式：必需段 + 可选段（可选段 = 全量历史）")


# ---------------------------------------------------------------------- 2
def _report_retention(sessions: dict[int, Session], counter) -> None:
    section("二、早期证据在 50 轮下还剩多少（按预算）")
    print(f"{'任务':<12}{'必需':>6}  {'1024':<28}{'2048':<28}{'4096':<28}")
    print("-" * 96)
    for task in TASKS:
        session = sessions[50]
        need = len(task.requires(session))
        cells = []
        for budget in BUDGETS:
            pin = assemble(task, session, policy="pinned", budget=budget, counter=counter)
            rec = assemble(task, session, policy="recency", budget=budget, counter=counter)
            if need == 0:
                cells.append("—")
                continue
            cell = f"pinned {len(pin.retained_required)}/{len(pin.required_ids)}"
            if pin.over_budget:
                cell += "(超预算)"
            if rec.retention < pin.retention:
                cell += f" | recency {len(rec.retained_required)}/{len(rec.required_ids)}"
            cells.append(cell)
        print(f"{task.key:<12}{need:>6}  " + "".join(f"{c:<28}" for c in cells))
    print("\n只有预算真正生效时，pinned 与 recency 才会分开。")


# ---------------------------------------------------------------------- 3
def _report_budget_matrix(sessions: dict[int, Session], counter) -> None:
    section("三、预算矩阵（可答 / 触顶）")
    for policy in ("pinned", "recency"):
        print(f"\n策略 {policy}")
        header = f"{'预算':<8}" + "".join(f"{f'{t} 轮':>18}" for t in TURN_POINTS)
        print(header)
        for budget in BUDGETS:
            cells = []
            for turns in TURN_POINTS:
                results = [
                    assemble(task, sessions[turns], policy=policy, budget=budget, counter=counter)
                    for task in TASKS
                ]
                ok = sum(1 for r in results if r.answerable)
                capped = sum(1 for r in results if r.over_budget)
                cells.append(f"{ok}/{len(TASKS)} 触顶{capped}")
            print(f"{budget:<8}" + "".join(f"{cell:>18}" for cell in cells))


# ---------------------------------------------------------------------- 4
def _report_drift(sessions: dict[int, Session], counter) -> None:
    section("四、E4 漂移：50 轮相对 1 轮（并标出预算是否真的生效）")
    print(f"{'任务':<12}{'1024':>18}{'2048':>18}{'4096':>18}")
    print("-" * 66)
    for task in TASKS:
        cells = []
        for budget in BUDGETS:
            first = assemble(task, sessions[1], policy="pinned", budget=budget, counter=counter)
            last = assemble(task, sessions[50], policy="pinned", budget=budget, counter=counter)
            drift = (last.total_tokens / first.total_tokens - 1) * 100 if first.total_tokens else 0.0
            trimmed = last.dropped_lines
            mark = f"{drift:+.0f}%" + (f" 裁{trimmed}" if trimmed else " 未生效")
            cells.append(mark)
        print(f"{task.key:<12}" + "".join(f"{cell:>18}" for cell in cells))
    print("\n「未生效」= 全量历史都塞得下，漂移就是原始增长，不代表 E4 被违反。")
    print("「裁 N」= 预算真的起作用了，这时的漂移才是在测 E4。")


# ---------------------------------------------------------------------- 4.5
def _report_saturation(counter) -> None:
    section("四点五、注入量随轮数怎么变（看「有上界」而不是「一开始就平」）")
    big = build_session(200)
    points = (1, 10, 50, 100, 200)
    print(f"{'预算':<8}" + "".join(f"{f'{t} 轮':>12}" for t in points))
    print("-" * (8 + 12 * len(points)))
    for budget in BUDGETS:
        cells = []
        for turns in points:
            session = prefix(big, turns)
            results = [
                assemble(task, session, policy="pinned", budget=budget, counter=counter)
                for task in TASKS
            ]
            # 超预算的装配按设计返回全部必需段，总量当然会越界；它们不是「已发出的请求」
            fitting = [r.total_tokens for r in results if not r.over_budget]
            cells.append(max(fitting) if fitting else None)
        print(f"{budget:<8}" + "".join(f"{cell:>12,}" if cell is not None else f"{'—':>12}" for cell in cells))
        tail = cells[-2:]
        if tail[0] and tail[1]:
            drift = (tail[1] / tail[0] - 1) * 100
            state = "已饱和" if abs(drift) < 15 else "仍未饱和"
            print(f"{'':<8}{'饱和后漂移（100→200 轮）：' + f'{drift:+.1f}%（{state}）':>48}")
    print("\n预算一栏的硬上界是它自己：涨到某一点就不再涨。")
    print("「第 1 轮就恒定」是个错误期待——真正的性质是**有界 + 饱和后恒定**。")


# ---------------------------------------------------------------------- 5
def _report_capacity(counter) -> None:
    section("五、容量边界：每个预算能撑到多少轮")
    big = build_session(max(CAPACITY_POINTS))
    steps = sorted({*range(10, max(CAPACITY_POINTS) + 1, 10), *CAPACITY_POINTS})
    print(f"{'预算':<8}{'不触顶的最大轮数':>20}{'该点最大注入':>16}{'收紧任务':>14}")
    print("-" * 60)
    for budget in BUDGETS:
        best_turns, best_tokens, binder = 0, 0, "-"
        for turns in steps:
            session = prefix(big, turns)
            results = [
                (task.key, assemble(task, session, policy="pinned", budget=budget, counter=counter))
                for task in TASKS
            ]
            if any(r.over_budget for _, r in results):
                binder = next(key for key, r in results if r.over_budget)
                break
            best_turns = turns
            best_tokens = max(r.total_tokens + r.reserve for _, r in results)
        print(f"{budget:<8}{best_turns:>20}{best_tokens:>16,}{binder:>14}")
    print("\n「收紧任务」= 第一个把预算顶爆的任务。几乎总是 T3（必需证据随轮数线性增长）。")


# ---------------------------------------------------------------------- 6
def _report_receipts(sessions: dict[int, Session], counter) -> None:
    section("六、回执重建校验")
    checked = 0
    failed = 0
    for budget in BUDGETS:
        for turns in TURN_POINTS:
            for task in TASKS:
                for policy in ("pinned", "recency"):
                    result = assemble(
                        task, sessions[turns], policy=policy, budget=budget, counter=counter
                    )
                    checked += 1
                    if not verify_receipt(result):
                        failed += 1
    print(f"检查 {checked} 份装配结果：回执重建成功 {checked - failed}，失败 {failed}")
    if failed:
        print("⚠️ 回执与 prompt 不一致——Composer 的「可解释」前提不成立")


# ---------------------------------------------------------------------- 6
def _report_tokenizer_sensitivity(sessions: dict[int, Session], primary, secondary) -> None:
    section("七、分词器敏感性")
    if secondary is None:
        print("对照分词器不可用，跳过")
        return
    print(f"{'任务':<12}{'历史':>6}{'o200k':>10}{'cl100k':>10}{'偏差':>10}")
    print("-" * 50)
    worst = 0.0
    for task in TASKS:
        for turns in (1, 50):
            a = assemble(
                task, sessions[turns], policy="pinned", budget=BUDGETS[-1], counter=primary
            ).total_tokens
            b = assemble(
                task, sessions[turns], policy="pinned", budget=BUDGETS[-1], counter=secondary
            ).total_tokens
            delta = (b / a - 1) * 100 if a else 0.0
            worst = max(worst, abs(delta))
            print(f"{task.key:<12}{turns:>6}{a:>10,}{b:>10,}{delta:>+9.1f}%")
    print(f"\n最大分词器偏差 {worst:.1f}%——换模型时默认预算要按比例复核，不能照抄。")


# ---------------------------------------------------------------------- 7
def _conclude() -> None:
    section("八、结论怎么读")
    print(
        "· 预算小到必需段都放不下时，正确行为是**返回超预算**，不是悄悄砍证据。\n"
        "· pinned 与 recency 的差距，就是「必需证据固定保留」这条规则的价格。\n"
        "· E4 的 ±15% 只能对可选段成立；必需证据随任务增长时，它必然被突破——\n"
        "  这时该改的是任务分解（把大任务拆成多次装配），不是继续压预算。"
    )


if __name__ == "__main__":
    raise SystemExit(main())
