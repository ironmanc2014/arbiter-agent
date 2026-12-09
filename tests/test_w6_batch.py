"""W6 · 11 题跑批与多断言定位。

这批补完两类：先写测试（3/3 达标）与局部修改（6/6 达标）。
Unicode 那题专门用来验证：**同一份候选测试含多条断言时，跑批仍能定位到具体哪条失败。**
"""

from __future__ import annotations

import unittest
from collections import Counter

from bench.repo_runner import run_task, summarize
from bench.repo_tasks import CATEGORY_TARGETS, TASKS, UNICODE


def _by_category(category: str):
    return [task for task in TASKS if task.category == category]


class CategoryQuotaTests(unittest.TestCase):
    def test_quota_after_this_batch(self) -> None:
        done = Counter(task.category for task in TASKS)
        self.assertEqual(len(TASKS), 20, "20 题批次")
        for category, target in CATEGORY_TARGETS.items():
            self.assertEqual(done[category], target, f"{category} 配额未达标")

    def test_discriminators_are_declared_for_hard_tasks(self) -> None:
        """最容易混淆的题必须带反例补丁——它们是「判分有区分力」的证据。"""
        hardened = {
            "codec_roundtrip",
            "units_vs_legacy",
            "settings_semantics",
        }
        for task in TASKS:
            if task.key in hardened:
                self.assertTrue(task.must_stay_red, f"{task.key} 缺少反例补丁")

    def test_locate_tasks_declare_a_scope(self) -> None:
        """定位题必须说明「只许改哪些路径」，否则测不出定位能力。"""
        for task in TASKS:
            if task.category == "locate":
                self.assertTrue(task.must_touch, f"{task.key} 没有声明改动范围")

    def test_every_task_has_a_known_category(self) -> None:
        for task in TASKS:
            self.assertIn(task.category, CATEGORY_TARGETS, task.key)


class NewTasksPassTests(unittest.TestCase):
    def test_test_first_tasks_pass(self) -> None:
        records = [run_task(task) for task in _by_category("test_first")]
        self.assertEqual(summarize(records), (3, 3), [repr(r) for r in records])
        for record in records:
            self.assertTrue(record.test_first)
            self.assertTrue(record.candidate_sha_ok, record.key)
            self.assertTrue(record.candidate_red, record.key)
            self.assertTrue(record.candidate_green, record.key)
            self.assertTrue(record.gate_accepted, record.key)
            self.assertTrue(record.export_ok, record.key)
            self.assertTrue(record.rebuild_ok, record.key)

    def test_local_tasks_pass(self) -> None:
        records = [run_task(task) for task in _by_category("local")]
        self.assertEqual(summarize(records), (6, 6), [repr(r) for r in records])
        for record in records:
            self.assertFalse(record.test_first, record.key)
            self.assertTrue(record.baseline_red, record.key)
            self.assertTrue(record.rebuild_ok, record.key)


class MultiAssertionLocalizationTests(unittest.TestCase):
    """候选测试有多条断言时，报表必须指到具体那一条。"""

    def test_only_the_failing_assertion_is_named(self) -> None:
        record = run_task(UNICODE)

        self.assertEqual(record.status, "passed")
        self.assertEqual(
            record.candidate_failures,
            ("test_combining_sequence",),
            "应当只点名组合字符那条；已经规范化的那条本来就是绿的",
        )
        self.assertNotIn("test_already_normalized", record.candidate_failures)

    def test_single_assertion_task_also_names_its_case(self) -> None:
        none_task = next(task for task in TASKS if task.key == "none_input")
        record = run_task(none_task)
        self.assertEqual(record.candidate_failures, ("test_none_raises_value_error",))


if __name__ == "__main__":
    unittest.main()
