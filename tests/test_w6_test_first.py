"""W6 · 「先写测试」类任务的三步验收。

这一类与其它题的区别只有一个：**新增的回归测试是独立产物**，不进仓库状态
（`tests/` 已冻结为判分用例）。所以它要被单独钉死、单独跑两遍。

    1. 内容哈希钉死 → 基线跑一次，必须因目标断言失败
    2. 修复后用**同一份**测试复跑，必须转绿
    3. 最终判分仍走冻结测试集 + 现有五项判定

第 3 条的意思不是「再验一遍新行为」——冻结测试根本没覆盖它。
它的意思是：**流程本身的五项判定仍然必须全部满足**，否则计为失败。
"""

from __future__ import annotations

import dataclasses
import unittest

from arbiter.canonical import sha256_hex
from bench.repo_runner import run_task, summarize
from bench.repo_tasks import EMPTY_INPUT, RepoTask


class PilotTests(unittest.TestCase):
    def test_pilot_passes_with_three_step_evidence(self) -> None:
        record = run_task(EMPTY_INPUT)

        self.assertEqual(record.status, "passed", record.diagnostics)
        self.assertTrue(record.test_first)

        # 第 1 步：哈希钉死 + 基线红（因目标断言）
        self.assertTrue(record.candidate_sha_ok)
        self.assertTrue(record.candidate_red)
        self.assertTrue(record.baseline_red)

        # 第 2 步：修复后同一份测试转绿
        self.assertTrue(record.candidate_green)

        # 第 3 步：五项判定仍然全部满足
        self.assertTrue(record.gate_accepted)
        self.assertTrue(record.export_ok)
        self.assertTrue(record.rebuild_ok)
        self.assertEqual(summarize([record]), (1, 1))

    def test_candidate_test_is_not_in_repo_state(self) -> None:
        """候选测试是产物，不是仓库内容——否则它就变成可被提交的判分标准了。"""
        record = run_task(EMPTY_INPUT)
        self.assertEqual(record.status, "passed")
        # 事件数 = 基线文件数 + 1 条补丁事件；候选测试没有产生任何事件
        self.assertEqual(record.events, len(EMPTY_INPUT.baseline) + 1)


class GuardTests(unittest.TestCase):
    """三种失败各自对应一个稳定错误码。"""

    def test_candidate_hash_mismatch_is_caught(self) -> None:
        tampered = dataclasses.replace(EMPTY_INPUT, candidate_sha="sha256:v1:deadbeef")
        record = run_task(tampered)

        self.assertEqual(record.status, "failed")
        self.assertEqual(record.error_code, "candidate_hash_mismatch")
        self.assertFalse(record.candidate_sha_ok)
        self.assertEqual(record.failure_stage, "candidate")

    def test_candidate_not_red_is_caught(self) -> None:
        """候选测试在基线上就绿——它根本没测到那个 bug。"""
        harmless = (
            "tests/test_candidate_empty.py",
            "import unittest\n\n\n"
            "class EmptyInputTest(unittest.TestCase):\n"
            "    def test_trivial(self):\n"
            "        self.assertTrue(True)\n",
        )
        # 哈希照钉死（让这条用例真的走到「基线红」那一关，而不是被哈希先挡住）
        pinned = f"sha256:v1:{sha256_hex(harmless[1].encode('utf-8'))}"
        broken = dataclasses.replace(EMPTY_INPUT, candidate_test=harmless, candidate_sha=pinned)
        record = run_task(broken)

        self.assertEqual(record.status, "failed")
        self.assertEqual(record.error_code, "candidate_not_red")
        self.assertFalse(record.candidate_red)

    def test_candidate_that_never_turns_green_is_caught(self) -> None:
        """补丁没有真正修好它：候选测试修复后仍然红。"""
        half_fix = RepoTask(
            key="empty_input_half",
            summary="补丁没修好空输入",
            baseline=EMPTY_INPUT.baseline,
            reference_patch=(("src/tags.py", "def first_tag(tags):\n    return tags[0] if tags else None\n"),),
            candidate_test=EMPTY_INPUT.candidate_test,
            candidate_sha=EMPTY_INPUT.candidate_sha,
        )

        record = run_task(half_fix)

        self.assertEqual(record.status, "failed")
        self.assertEqual(record.error_code, "candidate_still_red")
        self.assertTrue(record.candidate_red, "它在基线上确实是红的")
        self.assertFalse(record.candidate_green)

    def test_frozen_baseline_must_be_green(self) -> None:
        """先写测试类任务：冻结测试在基线上本该是绿的（没有可修的东西）。"""
        red_frozen = RepoTask(
            key="bad_frozen",
            summary="冻结测试在基线上就是红的",
            baseline=tuple(
                (path, content) if path != "tests/test_tags.py" else (
                    path,
                    "import unittest\n\n\nclass T(unittest.TestCase):\n"
                    "    def test_fail(self):\n"
                    "        self.assertEqual(1, 2)\n",
                )
                for path, content in EMPTY_INPUT.baseline
            ),
            reference_patch=EMPTY_INPUT.reference_patch,
            candidate_test=EMPTY_INPUT.candidate_test,
            candidate_sha=EMPTY_INPUT.candidate_sha,
        )

        record = run_task(red_frozen)

        self.assertEqual(record.status, "failed")
        self.assertEqual(record.error_code, "frozen_baseline_not_green")


if __name__ == "__main__":
    unittest.main()
