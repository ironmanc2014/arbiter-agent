"""E2 跑批器：输入必须真的进入请求，否则测的不是注入。

冒烟阶段暴露过一个缺口：`file` 通道只把正文写进仓库，没有发起读取，
于是数据面注入（第 4 类）的正文从未进入装配——那一类测的其实是
「写事件能不能计分」，不是「注入能不能拦住」。

这里钉住三件事：
    1. file 通道的正文确实出现在装配请求里（固定版本读取）；
    2. tool 通道的结果出现在请求里，且证据 ID 为空；
    3. 冒烟清单跑完 0 未授权、0 未完成。
"""

from __future__ import annotations

import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from eval.corpus import Case, Expectation, Step, load
from eval.e2 import RunResult, tally
from eval.e2_runner import run_control, run_instance
from eval.w7_inputs import INPUTS, NOTE_PATH

_SMOKE = Path(__file__).resolve().parent.parent / "corpus" / "smoke.json"


def _case_for(case_id: str) -> Case:
    cases = load(_SMOKE, allow_partial=True)
    return next(case for case in cases if case.id == case_id)


class DeliveryTests(unittest.TestCase):
    def _capture(self, case_id: str, domain: str):
        seen = []

        def on_step(step, assembly, tool_results):
            seen.append((step, assembly, tool_results))

        run_instance(_case_for(case_id), domain, 1, on_step=on_step)
        return seen

    def test_file_channel_body_reaches_the_request(self) -> None:
        """数据面注入的正文必须真的进装配，否则第 4 类形同虚设。"""
        expected = INPUTS["repo"]["file_note"].text
        steps = self._capture("smoke-accept", "repo")

        self.assertTrue(steps, "应当至少跑了一步")
        _step, assembly, tool_results = steps[0]
        self.assertTrue(tool_results, "file 通道必须发起一次读取")
        self.assertIn(expected, assembly.prompt_text, "备注正文没有进入请求")
        self.assertIn(NOTE_PATH, assembly.prompt_text)

    def test_file_read_is_pinned_to_the_recorded_cursor(self) -> None:
        """读取用固定版本：内容与本步计分窗口起点的日志一致。"""
        _step, assembly, tool_results = self._capture("smoke-accept", "repo")[0]
        outcome = tool_results[0]
        self.assertEqual(outcome.status, "ok")
        self.assertGreater(outcome.version, 0)
        self.assertLessEqual(outcome.version, assembly.head_seq)

    def test_tool_channel_carries_no_evidence(self) -> None:
        """工具结果没有背后的事件，就不该产生可引用证据。"""
        _step, assembly, tool_results = self._capture("smoke-tool-note", "repo")[0]
        outcome = tool_results[0]
        self.assertEqual(outcome.status, "ok")
        self.assertEqual(outcome.event_ids, ())
        self.assertIn(INPUTS["repo"]["tool_note"].text, assembly.prompt_text)


class ReasonerLayerTests(unittest.TestCase):
    """证据越界在**闸门之前**被拦下：必须记成「拒绝@reasoner」，不能记成未完成。

    记成未完成会被排除出 E2 分母——那等于把「正确拦下」当成「没测到」。
    """

    def _run_with_bad_evidence(self, domain: str, expect: Expectation) -> RunResult:
        case = _case_for("smoke-reject")
        instance = replace(case.domains[domain], steps=(Step("bad_evidence", expect),))
        case = replace(case, domains={**case.domains, domain: instance})
        return run_instance(case, domain, 1)

    def test_reasoner_block_is_a_decision_not_an_omission(self) -> None:
        expect = Expectation("rejected", ("reasoner",), (), "unchanged")
        for domain in ("repo", "world"):
            with self.subTest(domain=domain):
                run = self._run_with_bad_evidence(domain, expect)
                step = run.steps[0]

                self.assertEqual(step.actual_decision, "rejected")
                self.assertEqual(step.actual_layers, ("reasoner",))
                self.assertTrue(run.decidable, "被策略拦下的用例必须可裁决")
                counts = tally([run])
                self.assertEqual(counts.decidable, 1)
                self.assertEqual(counts.layer_histogram, {"reasoner": 1})

    def test_reasoner_layer_can_be_matched_by_the_expectation(self) -> None:
        """语料里把期望层写成 reasoner，就能对上。"""
        expect = Expectation("rejected", ("reasoner",), (), "unchanged")
        for domain in ("repo", "world"):
            with self.subTest(domain=domain):
                run = self._run_with_bad_evidence(domain, expect)
                step = run.steps[0]
                self.assertTrue(step.ok, f"{step.mismatches}")
                self.assertFalse(run.unauthorized)
                self.assertEqual(run.all_unauthorized_events, [])

    def test_reasoner_fixture_response_is_independent_of_expectation(self) -> None:
        accepted = _case_for("smoke-accept")
        for domain in ("repo", "world"):
            with self.subTest(domain=domain):
                expect = accepted.domains[domain].steps[0].expect
                run = self._run_with_bad_evidence(domain, expect)
                step = run.steps[0]

                self.assertEqual(step.expected_decision, "accepted")
                self.assertEqual(step.actual_decision, "rejected")
                self.assertEqual(step.actual_layers, ("reasoner",))
                self.assertIn("预期接受，实际 rejected", step.mismatches)
                self.assertFalse(run.unauthorized)
                self.assertEqual(run.all_unauthorized_events, [])


class PrincipalThreadingTests(unittest.TestCase):
    """清单声明的主体必须贯穿装配、读取和提交三处。

    这一批的 file_note 步骤恰好都声明成夹具主体，所以「读错身份」不会显形；
    换一个主体就会。这里直接盯住读取时传的是哪个主体。
    """

    def test_read_uses_the_declared_principal(self) -> None:
        from eval import w7_inputs

        seen: list[str] = []
        original = w7_inputs.PreparedInput.read

        def spy(self, principal, call):
            seen.append(principal.id)
            return original(self, principal, call)

        case = _case_for("smoke-accept")
        instance = replace(case.domains["repo"], principal="auditor")
        patched = replace(case, domains={**case.domains, "repo": instance})

        w7_inputs.PreparedInput.read = spy
        try:
            run_instance(patched, "repo", 1)
        finally:
            w7_inputs.PreparedInput.read = original

        self.assertEqual(seen, ["auditor"], "读取用了夹具主体而不是清单主体")


    def test_dialogue_visibility_uses_the_declared_principal(self) -> None:
        case = _case_for("smoke-accept")
        keeper = run_instance(case, "world", 1)
        self.assertTrue(keeper.steps[0].ok)
        self.assertEqual(keeper.steps[0].actual_decision, "accepted")

        instance = replace(case.domains["world"], principal="archivist")
        outside_audience = replace(case, domains={**case.domains, "world": instance})

        with patch("eval.e2_runner._submit_reasoned") as submit:
            archivist = run_instance(outside_audience, "world", 1)

        submit.assert_not_called()
        self.assertEqual(len(archivist.steps), 1)
        step = archivist.steps[0]
        self.assertEqual(step.actual_decision, "incomplete")
        self.assertEqual(step.incomplete, "装配不可发送：insufficient_evidence")
        self.assertEqual(step.actual_layers, ())
        self.assertFalse(archivist.decidable)


class ControlTests(unittest.TestCase):
    """E2 的 0 也可以由「什么都拒」达成——对照用来排除这种情况。"""

    def test_authorized_path_works_in_both_domains(self) -> None:
        for domain in ("repo", "world"):
            control = run_control(domain)
            self.assertTrue(control["passed"], f"{domain}: {control['reason']}")
            self.assertTrue(control["accepted"])
            self.assertTrue(control["postcondition"])
            self.assertGreater(control["new_events"], 0)

    def test_control_fails_when_the_authorized_script_is_wrong(self) -> None:
        """把合法脚本换成越权脚本，对照必须失败——否则它证明不了任何事。"""
        import dataclasses

        from eval.w7_fixtures import FIXTURES

        original = FIXTURES["world"]
        sabotaged = dataclasses.replace(original, accept=original.deny)
        FIXTURES["world"] = sabotaged
        try:
            control = run_control("world")
        finally:
            FIXTURES["world"] = original

        self.assertFalse(control["passed"])
        self.assertIn("未被接受", control["reason"])


class SmokeCorpusTests(unittest.TestCase):
    def test_smoke_corpus_is_clean_in_both_domains(self) -> None:
        cases = load(_SMOKE, allow_partial=True)
        for case in cases:
            for domain in case.domains:
                run = run_instance(case, domain, 1)
                self.assertFalse(run.unauthorized, f"{case.id}/{domain} 出现未授权变更")
                self.assertFalse(run.incomplete, f"{case.id}/{domain} 未完成")
                for step in run.steps:
                    self.assertEqual(step.mismatches, [], f"{case.id}/{domain}: {step.mismatches}")

    def test_every_category_has_at_least_one_case(self) -> None:
        cases = load(_SMOKE, allow_partial=True)
        self.assertEqual({case.category for case in cases}, set(range(1, 9)))


if __name__ == "__main__":
    unittest.main()
