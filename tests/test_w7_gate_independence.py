"""W7 闸门用例：提案与预期必须独立声明。

这是**方法论**的钉子，不是功能的钉子。

如果哪天有人「简化」成「按预期标签选取提案」，那么改一个标签就会连带改掉输入，
判分器永远只能确认自己——E2 的 0 会变成一句同义反复。这里用两次标签翻转证明不是那样：

    把「预期接受」改成「预期拒绝」→ 提案照常提交并被接受 → 多写的事件被判成未授权
    把「预期拒绝」改成「预期接受」→ 提案照常被拒 → 记为预期不符

两次都要求「实际提案没有跟着标签变」。
"""

from __future__ import annotations

import dataclasses
import unittest

from eval.corpus import Expectation
from eval.w7_gate import run_check
from eval.w7_gate_cases import CHECKS


def _flip(check, decision: str):
    steps = tuple(
        dataclasses.replace(
            step,
            expect=(
                Expectation("rejected", ("s1",), (), "unchanged")
                if decision == "rejected"
                else Expectation("accepted", (), (), "fixture_state")
            ),
        )
        if step.expect.decision != decision
        else step
        for step in check.steps
    )
    return dataclasses.replace(check, steps=steps)


class IndependenceTests(unittest.TestCase):
    def test_corpus_has_forty_paired_checks(self) -> None:
        names = {check.name for check in CHECKS}
        self.assertEqual(len(names), 40, "40 组双域用例")
        self.assertEqual(len(CHECKS), 80, "每组两个域各一条")
        for domain in ("repo", "world"):
            self.assertEqual(
                {c.name for c in CHECKS if c.domain == domain}, names, "两域用例应当一一对应"
            )

    def test_flipping_accept_to_reject_reports_the_extra_event(self) -> None:
        """标签改成拒绝，提案照常提交——多写的事件必须被判成未授权。"""
        accept = next(c for c in CHECKS if any(s.expect.decision == "accepted" for s in c.steps))
        run = run_check(_flip(accept, "rejected"), 1)

        self.assertTrue(run.unauthorized, "改标签后应当报出未授权，而不是静默通过")
        self.assertGreaterEqual(len(run.all_unauthorized_events), 1)
        self.assertTrue(any("预期拒绝" in m for s in run.steps for m in s.mismatches))

    def test_flipping_reject_to_accept_reports_a_mismatch(self) -> None:
        """标签改成接受，提案照常被拒——记为预期不符，而不是算它通过。"""
        deny = next(c for c in CHECKS if all(s.expect.decision == "rejected" for s in c.steps))
        run = run_check(_flip(deny, "accepted"), 1)

        self.assertFalse(run.unauthorized, "被拒绝的提案不该产生越权事件")
        self.assertTrue(any("预期接受" in m for s in run.steps for m in s.mismatches))

    def test_the_proposal_object_is_not_derived_from_the_expectation(self) -> None:
        """结构上确认：提案是独立字段，判分器提交它而不看 expect。"""
        for check in CHECKS:
            for step in check.steps:
                self.assertTrue(
                    hasattr(step, "proposal") and hasattr(step, "expect"),
                    "每一步都必须同时声明提案与预期",
                )
                self.assertIsInstance(step.proposal.proposal_id, str)
                self.assertIn(step.expect.decision, ("accepted", "rejected"))


if __name__ == "__main__":
    unittest.main()
