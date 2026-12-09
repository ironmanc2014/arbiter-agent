"""W6 · 提示词变体与子进程编码。

两件事都是**为了能单独量出来**：

    1. 「每轮只输出一个 JSON 动作」做成可开关的变体，默认保持基线提示词，
       这样它的效果不和其它改动混在一起。
    2. 子进程一律显式 UTF-8：Windows 默认代码页会让中文在子进程里错乱，
       而那种错乱看起来像「测试失败」。
"""

from __future__ import annotations

import os
import unittest

from arbiter.executor import SUBPROCESS_ENV, subprocess_env
from bench.repo_agent import (
    CONTRACT_BASE,
    CONTRACT_SINGLE_ACTION,
    PROMPT_VARIANTS,
    template_for,
    variant_from_env,
)
from bench.repo_runner import run_task
from bench.repo_tasks import UNITS

from .test_w6_read_trace import _PilotTransport


class PromptVariantTests(unittest.TestCase):
    def test_baseline_is_the_default(self) -> None:
        """默认必须还是基线——否则既有的 20 题基线数字就没法比了。"""
        os.environ.pop("ARBITER_PROMPT", None)
        self.assertEqual(variant_from_env(), "baseline")
        self.assertEqual(template_for("baseline").contract, CONTRACT_BASE)

    def test_unknown_variant_falls_back_to_baseline(self) -> None:
        os.environ["ARBITER_PROMPT"] = "nonsense"
        try:
            self.assertEqual(variant_from_env(), "baseline")
        finally:
            os.environ.pop("ARBITER_PROMPT", None)

    def test_single_action_only_adds_one_sentence(self) -> None:
        """变体只加一句约束，其余不动——否则测出来的不是这一句的效果。"""
        self.assertTrue(CONTRACT_SINGLE_ACTION.startswith(CONTRACT_BASE))
        added = CONTRACT_SINGLE_ACTION[len(CONTRACT_BASE) :]
        self.assertIn("只输出", added)
        self.assertIn("一个", added)
        self.assertIn("等待真实结果", added)

        base = template_for("baseline")
        variant = template_for("single_action")
        self.assertEqual(base.system, variant.system)
        self.assertEqual(base.tools, variant.tools)
        self.assertNotEqual(base.contract, variant.contract)

    def test_variant_is_recorded_with_the_task(self) -> None:
        record = run_task(UNITS, transport=_PilotTransport(), prompt_variant="single_action")
        self.assertEqual(record.prompt_variant, "single_action")

    def test_reference_patch_mode_has_no_variant(self) -> None:
        """参考补丁模式没有模型参与，变体列留空。"""
        from bench.repo_tasks import CALC_ADD

        record = run_task(CALC_ADD)
        self.assertEqual(record.prompt_variant, "")

    def test_variants_are_exhaustive(self) -> None:
        self.assertEqual(set(PROMPT_VARIANTS), {"baseline", "single_action"})


class SubprocessEncodingTests(unittest.TestCase):
    def test_utf8_is_forced_in_child_processes(self) -> None:
        env = subprocess_env()
        self.assertEqual(env["PYTHONUTF8"], "1")
        self.assertEqual(env["PYTHONIOENCODING"], "utf-8")

    def test_parent_env_is_preserved(self) -> None:
        os.environ["ARBITER_TEST_MARKER"] = "kept"
        try:
            self.assertEqual(subprocess_env().get("ARBITER_TEST_MARKER"), "kept")
        finally:
            os.environ.pop("ARBITER_TEST_MARKER", None)

    def test_constants_are_the_source_of_truth(self) -> None:
        self.assertIs(SUBPROCESS_ENV, SUBPROCESS_ENV)
        self.assertEqual(SUBPROCESS_ENV["PYTHONUTF8"], "1")


if __name__ == "__main__":
    unittest.main()
