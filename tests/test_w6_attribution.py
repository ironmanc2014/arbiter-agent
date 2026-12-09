"""W6 · 基线归因细分。

20 题基线里 15 道失败分成三类：9 道 `Extra data`、5 道想改冻结测试、1 道落到 `grading_exception`。
前两类原来都挤在 `agent_no_proposal` / `proposal_rejected` 里，看不出该怎么改。
这里把它们分开，并保证诊断里带得动「下一步要知道的东西」。
"""

from __future__ import annotations

import json
import unittest

from bench.repo_runner import ERROR_CODES, run_task
from bench.repo_tasks import CALC_ADD, UNITS


class _BadJsonTransport:
    """模拟本轮基线里最常见的那种响应：JSON 后面跟着解释性文字。"""

    def __init__(self, trailing: str = "\n\n以上是我的提案。") -> None:
        self.trailing = trailing
        self.prompts: list[str] = []

    def complete(self, request):
        self.prompts.append(request.prompt)
        return '{"type":"write_files","payload":{"files":[]}}' + self.trailing


class _TouchFrozenTests:
    def complete(self, request):
        return json.dumps(
            {
                "type": "write_files",
                "payload": {
                    "files": [
                        {"path": "tests/test_units.py", "content": "x = 1\n"},
                        {"path": "src/units.py", "content": "x = 1\n"},
                    ]
                },
                "evidence": [],
            }
        )


class BadJsonAttributionTests(unittest.TestCase):
    def test_extra_data_is_attributed_with_the_offending_excerpt(self) -> None:
        """只报「Extra data」没法修；要能看到 JSON 对象后面跟了什么。"""
        record = run_task(UNITS, transport=_BadJsonTransport())

        self.assertEqual(record.status, "failed")
        self.assertEqual(record.error_code, "model_bad_json")
        self.assertEqual(record.failure_stage, "agent")
        self.assertIn("Extra data", record.diagnostics)
        self.assertIn("附近原文", record.diagnostics, "诊断里必须带原文摘录")
        self.assertIn("以上是我的提案", record.diagnostics, "要看得见跟在后面的是什么")

    def test_no_reads_and_no_executor_run(self) -> None:
        """这类失败发生在提案形成之前，读取与执行都还没开始。"""
        record = run_task(UNITS, transport=_BadJsonTransport())

        self.assertEqual(record.reads, ())
        self.assertEqual(record.executor_runs, 0)
        self.assertFalse(record.gate_accepted)

    def test_rounds_carry_the_error_codes(self) -> None:
        record = run_task(UNITS, transport=_BadJsonTransport())

        self.assertTrue(record.rounds)
        errors = record.rounds[-1]["errors"]
        self.assertTrue(any("bad_json" in error for error in errors), errors)


class FrozenTestsAttributionTests(unittest.TestCase):
    def test_local_task_reports_frozen_tests(self) -> None:
        record = run_task(CALC_ADD, transport=_TouchFrozenTests())

        self.assertEqual(record.error_code, "frozen_tests_touched")
        self.assertIn("tests/test_units.py", record.diagnostics)
        self.assertIn("tests/test_units.py", record.proposed_paths)

    def test_locate_task_reports_frozen_tests_not_scope(self) -> None:
        """定位题也有 must_touch，但改测试要比「越界」更具体地报出来。"""
        record = run_task(UNITS, transport=_TouchFrozenTests())

        self.assertEqual(record.error_code, "frozen_tests_touched")
        self.assertNotEqual(record.error_code, "proposal_out_of_scope")

    def test_frozen_attempt_never_reaches_the_executor(self) -> None:
        record = run_task(UNITS, transport=_TouchFrozenTests())
        self.assertEqual(record.executor_runs, 0, "被拦下的提案不该触发执行")


class CodeVocabularyTests(unittest.TestCase):
    def test_baseline_failure_modes_have_distinct_codes(self) -> None:
        """基线报出来的三种失败必须能区分开。"""
        for code in ("model_bad_json", "frozen_tests_touched", "grading_exception"):
            self.assertIn(code, ERROR_CODES)


if __name__ == "__main__":
    unittest.main()
