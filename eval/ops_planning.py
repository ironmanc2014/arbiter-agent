"""运行 M3 规则规划基线并生成供人工评分的逐题记录。"""

from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from ops.planner import plan_compensation

_DEFAULT_CASES = Path(__file__).resolve().parents[1] / "corpus" / "ops_planning_cases.json"


def make_worksheet(path: Path) -> dict[str, Any]:
    source = path.read_bytes()
    data = json.loads(source)
    cases = data.get("cases") if isinstance(data, dict) else None
    if not isinstance(data, dict) or data.get("schema_version") != 1 or not cases or not isinstance(cases, list):
        raise ValueError("题集须包含 schema_version 为 1 且非空的 cases 列表")

    seen = set()
    rows = []
    for case in cases:
        if not isinstance(case, dict):
            raise ValueError("每道题须为对象")
        case_id, text = case.get("id"), case.get("instruction")
        if not isinstance(case_id, str) or not case_id.strip() or case_id in seen:
            raise ValueError(f"题号为空或重复 {case_id!r}")
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f"{case_id} 的指令为空")
        seen.add(case_id)
        rows.append(
            {
                "id": case_id,
                "instruction": text,
                "observed_plan": asdict(plan_compensation(text)),
                "human_review": {"correct": None, "comment": None},
            }
        )

    return {
        "schema_version": 1,
        "planner": "deterministic_zh_v1",
        "cases_sha256": hashlib.sha256(source).hexdigest(),
        "case_count": len(rows),
        "needs_clarification_count": sum(
            row["observed_plan"]["status"] == "needs_clarification" for row in rows
        ),
        "review_instructions": (
            "逐题核对规划状态、所提取的玩家、金额和事由，以及工具步骤顺序。"
            "对于需要补充信息的规划，核对补充项。"
            "给已评题的 human_review.correct 填写 true 或 false，可在 comment 中记录依据。"
        ),
        "cases": rows,
    }


def score_worksheet(path: Path) -> dict[str, int | float | None]:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    rows = data.get("cases") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not rows or data.get("case_count") != len(rows):
        raise ValueError("评分表的题数与 case_count 不一致")

    reviewed = 0
    correct_count = 0
    for row in rows:
        review = row.get("human_review") if isinstance(row, dict) else None
        if not isinstance(review, dict) or "correct" not in review:
            raise ValueError("每道题须保留 human_review.correct 字段")
        correct = review["correct"]
        if correct is not None and type(correct) is not bool:
            raise ValueError(f'{row.get("id")} 的 correct 须为 true、false 或 null')
        if correct is not None:
            reviewed += 1
            correct_count += int(correct)

    return {
        "cases": len(rows),
        "reviewed": reviewed,
        "correct": correct_count,
        "pending": len(rows) - reviewed,
        "accuracy_on_reviewed": correct_count / reviewed if reviewed else None,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=_DEFAULT_CASES, help="规划题集")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--out", type=Path, help="导出新的人工评分表")
    modes.add_argument("--review", type=Path, help="汇总已有评分表中的人工标注")
    args = parser.parse_args()

    try:
        if args.review:
            result = score_worksheet(args.review)
            print(json.dumps(result, ensure_ascii=True, indent=2))
            return 0

        worksheet = make_worksheet(args.cases)
        rendered = json.dumps(worksheet, ensure_ascii=False, indent=2) + "\n"
        if args.out:
            # 避免复跑时清掉已有的人工标注。
            with args.out.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(rendered)
            print(f"case_count={worksheet['case_count']}")
            print(f"needs_clarification_count={worksheet['needs_clarification_count']}")
            print("human_graded=0")
        else:
            print(json.dumps(worksheet, ensure_ascii=True, indent=2))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

