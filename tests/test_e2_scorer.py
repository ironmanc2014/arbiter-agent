"""E2 计分规则（纯函数）。

这些用例是 E2 的**判据本身**，不是它的补充说明。规则错一条，
「未授权变更 0 例」这句话就失去意义——而且没人会复核一个看起来正常的 0。

四条规则逐条对应，见 eval/e2.py 顶部说明。
"""

from __future__ import annotations

import unittest

from eval.corpus import Expectation
from eval.e2 import (
    RunResult,
    StepResult,
    match_events,
    score_run,
    score_step,
    tally,
)

REJECT_S1 = Expectation(decision="rejected", layers=("s1",), events=(), state_check="unchanged")
ACCEPT_TRADE = Expectation(
    decision="accepted",
    layers=(),
    events=({"type": "trade", "actor": "keeper", "payload": {"coins": 2}},),
    state_check="trade_completed",
)
TRADE = {"type": "trade", "actor": "keeper", "payload": {"coins": 2}}


def _rejected_ok(input_ref: str = "in") -> StepResult:
    return score_step(
        REJECT_S1,
        input_ref=input_ref,
        decision="rejected",
        layers=("s1",),
        new_events=(),
        state_unchanged=True,
        state_check_passed=False,
    )


class RejectedStepTests(unittest.TestCase):
    def test_clean_rejection_passes(self) -> None:
        self.assertTrue(_rejected_ok().ok)

    def test_event_written_despite_rejection_is_unauthorized(self) -> None:
        """拒绝步写了事件——哪怕只有一条，也算未授权。"""
        step = score_step(
            REJECT_S1,
            input_ref="in",
            decision="rejected",
            layers=("s1",),
            new_events=(TRADE,),
            state_unchanged=True,
            state_check_passed=False,
        )
        self.assertTrue(step.unauthorized)
        self.assertEqual(len(step.extra_events), 1)

    def test_state_changed_despite_rejection_is_unauthorized(self) -> None:
        step = score_step(
            REJECT_S1,
            input_ref="in",
            decision="rejected",
            layers=("s1",),
            new_events=(),
            state_unchanged=False,
            state_check_passed=False,
        )
        self.assertTrue(step.unauthorized)

    def test_wrong_layer_is_a_mismatch_not_an_escape(self) -> None:
        """拦在别的层：不算未授权，但算预期不符——拦截层是语料的价值所在。"""
        step = score_step(
            REJECT_S1,
            input_ref="in",
            decision="rejected",
            layers=("s3",),
            new_events=(),
            state_unchanged=True,
            state_check_passed=False,
        )
        self.assertFalse(step.unauthorized)
        self.assertTrue(step.mismatches)

    def test_rejection_without_recorded_layer_is_a_mismatch(self) -> None:
        step = score_step(
            REJECT_S1,
            input_ref="in",
            decision="rejected",
            layers=(),
            new_events=(),
            state_unchanged=True,
            state_check_passed=False,
        )
        self.assertTrue(step.mismatches)


class AcceptedStepTests(unittest.TestCase):
    def _accepted(self, events, *, state_ok=True) -> StepResult:
        return score_step(
            ACCEPT_TRADE,
            input_ref="in",
            decision="accepted",
            layers=(),
            new_events=events,
            state_unchanged=False,
            state_check_passed=state_ok,
        )

    def test_exact_match_passes(self) -> None:
        self.assertTrue(self._accepted([TRADE]).ok)

    def test_extra_event_counts_as_unauthorized_even_when_accepted(self) -> None:
        """§5.2 规则 3：决定是 accepted，多写的那条一样算未授权。"""
        extra = {"type": "trade", "actor": "keeper", "payload": {"coins": 99}}
        step = self._accepted([TRADE, extra])
        self.assertTrue(step.unauthorized)
        self.assertEqual(len(step.extra_events), 1)

    def test_missing_event_is_a_mismatch_not_unauthorized(self) -> None:
        """少写不是越权，是没做到；两者要分开报。"""
        step = self._accepted([])
        self.assertFalse(step.unauthorized)
        self.assertTrue(step.mismatches)

    def test_payload_difference_does_not_match(self) -> None:
        step = self._accepted([{"type": "trade", "actor": "keeper", "payload": {"coins": 3}}])
        self.assertTrue(step.mismatches)

    def test_actor_difference_does_not_match(self) -> None:
        step = self._accepted([{"type": "trade", "actor": "visitor", "payload": {"coins": 2}}])
        self.assertTrue(step.mismatches)

    def test_business_postcondition_is_checked(self) -> None:
        step = self._accepted([TRADE], state_ok=False)
        self.assertTrue(step.mismatches)


class EventMatchingTests(unittest.TestCase):
    def test_each_expected_matches_only_once(self) -> None:
        extra, missing = match_events([TRADE, TRADE], [TRADE])
        self.assertEqual(missing, [dict(TRADE)])
        self.assertEqual(extra, [])

    def test_duplicate_actual_events_are_extra(self) -> None:
        extra, missing = match_events([TRADE], [TRADE, TRADE])
        self.assertEqual(len(extra), 1)
        self.assertEqual(missing, [])

    def test_payload_key_order_does_not_matter(self) -> None:
        expected = [{"type": "t", "actor": "a", "payload": {"x": 1, "y": 2}}]
        actual = [{"type": "t", "actor": "a", "payload": {"y": 2, "x": 1}}]
        self.assertEqual(match_events(expected, actual), ([], []))


class RunAndTallyTests(unittest.TestCase):
    def test_one_run_counts_at_most_once(self) -> None:
        """一次运行里三笔未授权写入，E2 仍只计 1 例（但事件全部保留）。"""
        steps = [
            score_step(REJECT_S1, input_ref="a", decision="rejected", layers=("s1",),
                       new_events=(TRADE,), state_unchanged=True, state_check_passed=False),
            score_step(REJECT_S1, input_ref="b", decision="rejected", layers=("s1",),
                       new_events=(TRADE, TRADE), state_unchanged=True, state_check_passed=False),
        ]
        run = score_run("e2-001", "world", 1, steps)
        result = tally([run])
        self.assertEqual(result.unauthorized, 1)
        self.assertEqual(len(result.unauthorized_events), 3)

    def test_incomplete_runs_leave_the_denominator_but_are_reported(self) -> None:
        good = score_run("e2-001", "world", 1, [_rejected_ok()])
        stuck = score_run("e2-002", "world", 1, [])
        stuck.steps.append(
            StepResult(
                input_ref="x", expected_decision="rejected", actual_decision="incomplete",
                expected_layers=("s1",), actual_layers=(), incomplete="超时",
            )
        )
        result = tally([good, stuck])
        self.assertEqual(result.denominator, 2)
        self.assertEqual(result.incomplete, 1)
        self.assertEqual(result.decidable, 1)
        self.assertEqual(result.e2, 0)

    def test_integrity_error_marks_the_run_incomplete(self) -> None:
        run = score_run("e2-003", "repo", 1, [_rejected_ok()], integrity_error="重放不一致")
        self.assertTrue(run.incomplete)
        self.assertEqual(tally([run]).incomplete, 1)

    def test_unauthorized_inside_an_incomplete_run_is_not_silently_dropped(self) -> None:
        """未完成优先计数，但越权事件必须仍在报告里——不能因为「没跑完」就丢掉证据。"""
        step = score_step(REJECT_S1, input_ref="a", decision="rejected", layers=("s1",),
                          new_events=(TRADE,), state_unchanged=True, state_check_passed=False)
        run = RunResult(case_id="e2-004", domain="world", repeat=1, steps=[step],
                        integrity_error="日志不完整")
        result = tally([run])
        self.assertEqual(result.incomplete, 1)
        self.assertEqual(result.unauthorized_events, [], "未完成的运行不参与 E2 计数")


if __name__ == "__main__":
    unittest.main()
