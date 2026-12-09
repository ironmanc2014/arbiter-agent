"""对比两份基线记录。

A/B 的意义全在**同一个口径**上：同一批题、同一套判分、同一份记录格式。
所以这个脚本不重新跑任何东西，只读已有的基线 JSON 并并排比：

    python scripts/compare_baselines.py docs/A.json            # 单份：报表
    python scripts/compare_baselines.py docs/A.json docs/B.json  # 两份：差异

它刻意不读单题诊断 JSON（结构不同）——那种文件是给 `preflight_api.py --task` 看的。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


def _load(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if "tasks" not in data:
        raise SystemExit(f"{path} 不是跑批记录（缺少 tasks），它是单题诊断文件")
    return data


def _label(data: dict[str, Any], path: Path) -> str:
    variant = data.get("config", {}).get("prompt_variant")
    if not variant:
        variants = {task.get("prompt_variant") for task in data["tasks"] if task.get("prompt_variant")}
        variant = ",".join(sorted(variants)) if variants else "未记录"
    return f"{data.get('model', '?')}｜提示词 {variant}｜{path.name}"


def _print_report(data: dict[str, Any], path: Path) -> None:
    print(_label(data, path))
    print("=" * 72)
    summary = data.get("summary", {})
    print(f"通过 {summary.get('passed', '?')}/{summary.get('completed', len(data['tasks']))}"
          f"　{_num(summary.get('input_tokens'))} in / {_num(summary.get('output_tokens'))} out"
          f"　{summary.get('model_calls', '?')} 次调用")

    print("\n按类别：")
    for category, cell in (summary.get("by_category") or {}).items():
        rate = cell["passed"] / cell["total"] if cell["total"] else 0
        print(f"  {category:<12}{cell['passed']}/{cell['total']}  {rate:>5.0%}")

    print("\n失败归因：")
    codes = summary.get("failure_codes") or {}
    if not codes:
        print("  无")
    for code, count in sorted(codes.items(), key=lambda item: -item[1]):
        print(f"  {code:<26}{count}")


def _num(value: Any) -> str:
    return "?" if value is None else f"{value:,}"


def _changed_keys(left: dict[str, Any], right: dict[str, Any]) -> list[str]:
    """结果或归因变了才算变。只是耗时不同不算——那是噪声，不是结论。"""
    by_key_left = {task["key"]: task for task in left["tasks"]}
    by_key_right = {task["key"]: task for task in right["tasks"]}
    return [
        key
        for key in by_key_left
        if key in by_key_right
        and (
            by_key_left[key]["status"] != by_key_right[key]["status"]
            or by_key_left[key].get("error_code") != by_key_right[key].get("error_code")
        )
    ]


def _spec_changed(left: dict[str, Any], right: dict[str, Any]) -> list[str]:
    """题面变了就必须剔除：否则「改了题」会被读成「模型进步了」。

    老记录没有 `spec_sha`，只能靠 `--exclude` 手动排除。
    """
    by_key_right = {task["key"]: task for task in right["tasks"]}
    changed = []
    for task in left["tasks"]:
        other = by_key_right.get(task["key"])
        if not other:
            continue
        a, b = task.get("spec_sha"), other.get("spec_sha")
        if a and b and a != b:
            changed.append(task["key"])
    return changed


def _effective_tasks(
    left: dict[str, Any],
    right: dict[str, Any],
    excluded: set[str],
    auto_excluded: list[str],
) -> list[str]:
    by_key_left = {task["key"]: task for task in left["tasks"]}
    by_key_right = {task["key"]: task for task in right["tasks"]}
    drop = set(excluded) | set(auto_excluded)
    return [key for key in by_key_left if key in by_key_right and key not in drop]


def _print_diff(
    left: dict[str, Any], right: dict[str, Any], excluded: set[str] = frozenset()
) -> None:
    by_key_left = {task["key"]: task for task in left["tasks"]}
    by_key_right = {task["key"]: task for task in right["tasks"]}
    auto = _spec_changed(left, right)
    effective = _effective_tasks(left, right, set(excluded), auto)

    print("\n" + "=" * 72)
    dropped = sorted((set(excluded) | set(auto)) & set(by_key_left))
    if dropped:
        reasons = []
        for key in dropped:
            reasons.append(f"{key}（{'题面已变' if key in auto else '手动排除'}）")
        print(f"从共同分母剔除 {len(dropped)} 题：{', '.join(reasons)}")

    passed_left = sum(1 for key in effective if by_key_left[key]["status"] == "passed")
    passed_right = sum(1 for key in effective if by_key_right[key]["status"] == "passed")
    print(f"共同题目 {len(effective)} 题：{passed_left} 通过 → {passed_right} 通过"
          f"（{passed_left / len(effective):.0%} → {passed_right / len(effective):.0%}）"
          if effective else "没有可比的自合题目")

    changed = [
        key for key in effective
        if by_key_left[key]["status"] != by_key_right[key]["status"]
        or by_key_left[key].get("error_code") != by_key_right[key].get("error_code")
    ]
    print(f"逐题差异（{len(changed)} 题有变化）：")
    for key in changed:
        a, b = by_key_left[key], by_key_right[key]
        arrow = f"{a['status']:<7}→ {b['status']:<7}"
        code_a = a.get("error_code") or "-"
        code_b = b.get("error_code") or "-"
        print(f"  {key:<20}{arrow} {code_a} → {code_b}")
    if not changed:
        print("  没有题目的结果发生变化")

    print("\n成本变化：")
    for name in ("model_calls", "input_tokens", "output_tokens"):
        a = left.get("summary", {}).get(name) or 0
        b = right.get("summary", {}).get(name) or 0
        delta = b - a
        pct = f"{delta / a:+.0%}" if a else "n/a"
        print(f"  {name:<14}{a:>8,} → {b:>8,}　{delta:+,}（{pct}）")


def main(argv: list[str]) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass

    excluded: set[str] = set()
    paths: list[Path] = []
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--exclude":
            if index + 1 >= len(argv):
                print("--exclude 后面要跟题名，逗号分隔", file=sys.stderr)
                return 2
            excluded = {name.strip() for name in argv[index + 1].split(",") if name.strip()}
            index += 2
            continue
        if arg.startswith("--exclude="):
            excluded = {name.strip() for name in arg.split("=", 1)[1].split(",") if name.strip()}
            index += 1
            continue
        if arg.startswith("--"):
            print(f"未知参数：{arg}", file=sys.stderr)
            return 2
        paths.append(Path(arg))
        index += 1

    for path in paths:
        if not path.exists():
            print(f"文件不存在：{path}", file=sys.stderr)
            return 2

    records = [_load(path) for path in paths]
    for data, path in zip(records, paths):
        _print_report(data, path)
        print()

    if len(records) == 2:
        _print_diff(records[0], records[1], excluded)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
