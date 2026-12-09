"""W6 任务跑批 CLI（薄壳：逻辑在 `bench/repo_runner.py`）。

计分口径只有一条：**`TaskRecord.status == "passed"`**。
基线红、闸门放行、提交后绿、导出一致、重建一致——五项任一不满足，这一题就是失败，
退出码非零。上一版脚本算出了五项却只看 `accepted`，这是被修掉的漏洞。

`ARBITER_FAULT` 用于故障注入验收（只作用于第一题）：
    export_mismatch / executor_timeout / grading_exception
正常跑批不设这个变量。

用法： python scripts/w6_tasks.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from bench.repo_runner import TaskRecord, run_task, summarize  # noqa: E402
from bench.repo_tasks import CATEGORY_TARGETS, TASKS  # noqa: E402

FAULTS = ("export_mismatch", "executor_timeout", "grading_exception")


def _setup_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass


def _print_table(records: list[TaskRecord]) -> None:
    print(
        f"\n{'任务':<20}{'类':>4}{'文件':>4}{'结果':>7}{'归因':<26}"
        f"{'模型':>5}{'读取':>5}{'执行':>5}{'载荷B':>8}{'重建':>9}"
    )
    print("-" * 100)
    for record in records:
        verdict = "PASS" if record.status == "passed" else "FAIL"
        attribution = "-"
        if record.status != "passed":
            attribution = f"{record.failure_stage}/{record.error_code}"[:26]
        kind = record.category[:4]
        print(
            f"{record.key:<20}{kind:>4}{record.files_changed:>4}{verdict:>7}{attribution:<26}"
            f"{record.model_calls:>5}{len(record.reads):>5}{record.executor_runs:>5}"
            f"{record.payload_bytes:>8,}{record.cold_rebuild_ms:>8.1f}ms"
        )

    _print_usage(records)
    _print_rounds(records)
    _print_failures(records)

    read_any = [r for r in records if r.reads]
    if read_any:
        print("\n读取轨迹（发起 → 装入 → 投递）：")
        for record in read_any:
            print(f"  · {record.key}")
            for item in record.reads:
                purpose = item.get("purpose") or "（未说明目的）"
                stage = "装入" if item.get("staged") else "未装入"
                shown = "已确认" if item.get("delivered") else "未确认"
                print(
                    f"      #{item['index']} {item['tool']} {item['path']}"
                    f"  status={item['status']} v={item['version']}"
                    f"  [{stage}/{shown}]  目的：{purpose}"
                )

    tf = [r for r in records if r.test_first]
    if tf:
        print("\n先写测试类的三步证据（哈希 / 基线红 / 修复后绿）：")
        for record in tf:
            print(
                f"  · {record.key}：hash={'OK' if record.candidate_sha_ok else 'X'}"
                f" 基线红={'OK' if record.candidate_red else 'X'}"
                f" 修复后绿={'OK' if record.candidate_green else 'X'}"
            )


def _print_usage(records: list[TaskRecord]) -> None:
    """逐题用量。调用次数不够——token 和「有几次真的带回了用量」才是成本口径。"""
    rows = [record for record in records if record.model_calls]
    if not rows:
        return
    print("\n用量（逐题）：")
    print(f"  {'任务':<20}{'调用':>6}{'带回用量':>10}{'输入':>9}{'输出':>9}")
    for record in rows:
        usage = record.model_usage or {}
        covered = usage.get("calls_with_usage")
        print(
            f"  {record.key:<20}{record.model_calls:>6}"
            f"{'—' if covered is None else covered:>10}"
            f"{_num(usage.get('input_tokens')):>9}{_num(usage.get('output_tokens')):>9}"
        )
    no_record = [r.key for r in rows if r.model_usage is None]
    zero_covered = [
        r.key for r in rows if r.model_usage and r.model_usage.get("calls_with_usage", 0) == 0
    ]
    if no_record:
        print(f"  · 无用量记录（脚本传输层没有 usage，属正常）：{', '.join(no_record)}")
    if zero_covered:
        print(f"  ⚠️ 端点没有返回 usage，token 记 null：{', '.join(zero_covered)}")


def _num(value) -> str:
    return "—" if value is None else f"{value:,}"


def _print_rounds(records: list[TaskRecord]) -> None:
    """逐轮决策。空读、第一轮就动手，都要能看出来。"""
    rows = [record for record in records if record.rounds]
    if not rows:
        return
    print("\n逐轮决策：")
    for record in rows:
        extra = f"　被拒 {record.rejections} 次" if record.rejections else ""
        print(f"  · {record.key}{extra}")
        for item in record.rounds:
            action = item["action"]
            if action == "tool":
                detail = f'{item["tool"]}（{item["purpose"] or "未说明目的"}）'
            else:
                detail = "提案" if action == "proposal" else "失败"
            print(f"      第 {item['round']} 轮  {action:<9}{detail}")


def _print_failures(records: list[TaskRecord]) -> None:
    rows = [record for record in records if record.status != "passed"]
    if not rows:
        return
    print("\n失败诊断：")
    for record in rows:
        print(f"  · {record.key}  {record.failure_stage}/{record.error_code}")
        if record.proposed_paths:
            print(f"      改动文件：{', '.join(record.proposed_paths)}")
        if record.proposal_preview:
            body = record.proposal_preview.replace("\n", " ⏎ ")
            print(f"      提案内容：{body[:220]}")
        if record.executor_detail:
            print(f"      测试回执：{record.executor_detail[:220]}")


def _print_quota(records: list[TaskRecord], tasks) -> None:
    """按能力配比核算。20 题的口径是 6/4/4/3/3，不看这个就不知道还差什么。"""
    from collections import Counter

    done = Counter(task.category for task in tasks)
    ok = Counter(
        task.category
        for task, record in zip(tasks, records)
        if record.status == "passed"
    )
    print("\n按配比（已覆盖 / 目标）：")
    line = []
    for category, target in CATEGORY_TARGETS.items():
        mark = "" if done[category] >= target else " ←"
        line.append(f"{category} {done[category]}/{target}（通过 {ok[category]}）{mark}")
    print("  " + " · ".join(line))
    print(f"  合计 {len(tasks)}/20")


def main() -> int:
    _setup_console()
    fault = os.environ.get("ARBITER_FAULT")
    if fault and fault not in FAULTS:
        print(f"未知故障注入：{fault!r}（可选：{', '.join(FAULTS)}）", file=sys.stderr)
        return 2

    only = {k for k in os.environ.get("ARBITER_ONLY", "").split(",") if k}
    tasks = [task for task in TASKS if not only or task.key in only]
    if not tasks:
        print(f"ARBITER_ONLY 没有匹配到任何任务：{sorted(only)}", file=sys.stderr)
        return 2

    transport = None
    if os.environ.get("ARBITER_TRANSPORT") == "api":
        from bench.api_transport import from_env

        try:
            transport = from_env()
        except Exception as exc:  # noqa: BLE001
            print(f"无法初始化 API 传输层：{exc}", file=sys.stderr)
            return 2
        from bench.repo_agent import variant_from_env

        print(f"⚠️ 真实 API 传输层｜提示词变体：{variant_from_env()}")

    print("Arbiter · W6 任务跑批")
    print("=" * 96)
    if fault:
        print(f"⚠️ 故障注入：{fault}（只作用于第一题）")

    records: list[TaskRecord] = []
    for index, task in enumerate(tasks):
        print(f"\n▶ 跑 {task.key} …", flush=True)
        record = run_task(task, fault=fault if index == 0 else None, transport=transport)
        records.append(record)
        mark = "PASS" if record.status == "passed" else "FAIL"
        detail = record.summary if record.status == "passed" else (
            f"{record.failure_stage}/{record.error_code}：{record.diagnostics}"
        )
        print(f"  {mark}  {detail}", flush=True)

    _print_table(records)

    _print_quota(records, tasks)

    passed, total = summarize(records)
    print("\n" + "-" * 96)
    print(f"任务通过 {passed}/{total}")
    for record in records:
        if record.status != "passed":
            print(f"  · {record.key}：{record.failure_stage}/{record.error_code}")

    if passed != total:
        print("\n门禁：未通过——有任务失败或归因不明，先修再扩题")
        return 1

    print("\n门禁：通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
