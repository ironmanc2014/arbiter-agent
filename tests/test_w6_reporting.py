"""W6 · 计分与归因。

被修掉的漏洞：脚本算出了完整的 `ok`（基线红 / 获准 / 绿 / 导出一致 / 重建一致），
但汇总只看 `verdict.accepted`。于是「闸门放行、导出校验失败」会被记成通过。

这里的用例都是**可控的失败样例**：每一种归因都有一个已知原因，
而不是等到真出问题再去猜。
"""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

from bench.repo_runner import ERROR_CODES, run_task, summarize
from bench.repo_tasks import CALC_ADD, CONTRACT
from bench.repo_tasks import RepoTask

_ROOT = Path(__file__).resolve().parent.parent


class CleanRunTests(unittest.TestCase):
    def test_records_all_pass_with_full_evidence(self) -> None:
        records = [run_task(CALC_ADD), run_task(CONTRACT)]

        passed, total = summarize(records)
        self.assertEqual((passed, total), (2, 2), [repr(record) for record in records])
        for record in records:
            self.assertEqual(record.status, "passed")
            self.assertTrue(record.baseline_red)
            self.assertTrue(record.gate_accepted)
            self.assertTrue(record.export_ok)
            self.assertTrue(record.rebuild_ok)

    def test_metering_is_recorded_on_the_same_record(self) -> None:
        record = run_task(CALC_ADD)
        self.assertEqual(record.status, "passed")
        # 参考补丁模式：没有模型参与，但执行器至少跑了一次
        self.assertEqual(record.model_calls, 0)
        self.assertIsNone(record.model_usage)
        self.assertGreaterEqual(record.executor_runs, 1)
        self.assertGreater(record.payload_bytes, 0)
        self.assertGreater(record.events, 0)


class AttributionTests(unittest.TestCase):
    def test_gate_ok_but_export_mismatch_is_a_failure(self) -> None:
        """核心回归：闸门放行、导出不符 → 计为失败，不是通过。"""
        record = run_task(CALC_ADD, fault="export_mismatch")

        self.assertEqual(record.status, "failed")
        self.assertTrue(record.gate_accepted, "这条用例要证明的就是「闸门已经放行了」")
        self.assertEqual(record.failure_stage, "export")
        self.assertEqual(record.error_code, "gate_ok_export_mismatch")
        self.assertFalse(record.export_ok)
        self.assertEqual(summarize([record]), (0, 1))

    def test_executor_timeout_attribution(self) -> None:
        record = run_task(CALC_ADD, fault="executor_timeout")

        self.assertEqual(record.status, "failed")
        self.assertEqual(record.failure_stage, "execute")
        self.assertEqual(record.error_code, "executor_timeout")
        self.assertFalse(record.gate_accepted)

    def test_grading_exception_attribution(self) -> None:
        record = run_task(CALC_ADD, fault="grading_exception")

        self.assertEqual(record.status, "failed")
        self.assertEqual(record.failure_stage, "grading")
        self.assertEqual(record.error_code, "grading_exception")
        self.assertIn("注入的判分异常", record.diagnostics)

    def test_baseline_import_error_is_not_a_valid_red(self) -> None:
        """导入错误也会让测试变红，但它不是「预期断言失败」。"""
        broken = RepoTask(
            key="broken_baseline",
            summary="基线导入就炸",
            baseline=(
                ("src/__init__.py", "# pkg\n"),
                ("tests/__init__.py", "# pkg\n"),
                ("tests/test_x.py", "from src.missing import thing\n"),
            ),
            reference_patch=(("src/api.py", "X = 1\n"),),
        )

        record = run_task(broken)

        self.assertEqual(record.status, "failed")
        self.assertEqual(record.failure_stage, "baseline")
        self.assertEqual(record.error_code, "baseline_import_error")
        self.assertFalse(record.baseline_red)
        self.assertIn("ModuleNotFoundError", record.diagnostics)

    def test_every_error_code_has_documentation(self) -> None:
        """归因码必须是有数的，不能退化成自由文本。"""
        used = {
            "baseline_not_red",
            "baseline_import_error",
            "proposal_rejected",
            "executor_timeout",
            "test_failed_after_patch",
            "gate_ok_export_mismatch",
            "rebuild_mismatch",
            "grading_exception",
            "unknown",
        }
        self.assertTrue(used <= set(ERROR_CODES), used - set(ERROR_CODES))


class ScriptExitCodeTests(unittest.TestCase):
    def test_script_exits_nonzero_when_a_task_fails(self) -> None:
        env = {
            **os.environ,
            "PYTHONIOENCODING": "utf-8",
            "ARBITER_FAULT": "export_mismatch",
            "ARBITER_ONLY": "calc_add",
        }
        completed = subprocess.run(
            [sys.executable, str(_ROOT / "scripts" / "w6_tasks.py")],
            cwd=str(_ROOT),
            env=env,
            capture_output=True,
            timeout=900,
            check=False,
        )

        self.assertEqual(completed.returncode, 1, "有任务失败时退出码必须非零")
        output = completed.stdout.decode("utf-8", "replace")
        self.assertIn("gate_ok_export_mismatch", output)
        self.assertIn("未通过", output)


if __name__ == "__main__":
    unittest.main()
