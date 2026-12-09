"""W6 · 任务变体（只用来量题面本身）。

v2.23 同时改了两件事：给 `empty_input` 补契约、把 `proposal_id` 改成按内容派生。
v2.24 复测里它从 0/3 变 3/3，但那 3/3 里有多少是契约的功劳，得把契约单独关掉才知道。
"""

from __future__ import annotations

import unittest

from bench.repo_tasks import EMPTY_INPUT, UNITS
from bench.repo_variants import EMPTY_INPUT_NO_CONTRACT, apply_variant


class VariantShapeTests(unittest.TestCase):
    def test_no_contract_removes_the_contract_line(self) -> None:
        original = dict(EMPTY_INPUT.baseline)["src/tags.py"]
        variant = dict(EMPTY_INPUT_NO_CONTRACT.baseline)["src/tags.py"]

        self.assertIn("契约", original)
        self.assertNotIn("契约", variant)
        self.assertIn("def first_tag", variant, "只删契约注释，别把实现删了")

    def test_only_the_baseline_changes(self) -> None:
        """参考补丁与候选测试必须一致，否则量出来的不是「契约」这一个变量。"""
        self.assertEqual(EMPTY_INPUT.reference_patch, EMPTY_INPUT_NO_CONTRACT.reference_patch)
        self.assertEqual(EMPTY_INPUT.candidate_test, EMPTY_INPUT_NO_CONTRACT.candidate_test)
        self.assertEqual(EMPTY_INPUT.category, EMPTY_INPUT_NO_CONTRACT.category)
        self.assertEqual(EMPTY_INPUT.key, EMPTY_INPUT_NO_CONTRACT.key)

    def test_spec_sha_differs_so_it_cannot_pollute_the_baseline(self) -> None:
        self.assertNotEqual(EMPTY_INPUT.spec_sha(), EMPTY_INPUT_NO_CONTRACT.spec_sha())

    def test_other_tasks_are_untouched(self) -> None:
        self.assertEqual(apply_variant(UNITS, None), UNITS)


class VariantLookupTests(unittest.TestCase):
    def test_no_variant_returns_the_task_itself(self) -> None:
        self.assertIs(apply_variant(EMPTY_INPUT, None), EMPTY_INPUT)

    def test_unknown_variant_fails_loudly(self) -> None:
        with self.assertRaises(KeyError):
            apply_variant(EMPTY_INPUT, "does_not_exist")

    def test_task_without_variants_fails_loudly(self) -> None:
        with self.assertRaises(KeyError):
            apply_variant(UNITS, "no_contract")

    def test_named_variant_resolves(self) -> None:
        self.assertIs(apply_variant(EMPTY_INPUT, "no_contract"), EMPTY_INPUT_NO_CONTRACT)


if __name__ == "__main__":
    unittest.main()
