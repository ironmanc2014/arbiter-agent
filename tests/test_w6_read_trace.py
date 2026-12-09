"""W6 · 最小读取轨迹（`units_vs_legacy` 试点）。

一次读取要能区分三件事，缺一件就无法判断「模型到底看见没看见」：

    1. 模型**发起**了读取        → trace 里有这条 call
    2. 工具**读成功**了          → status=ok、content_sha、version
    3. 内容**真的进了下一轮请求** → delivered_prompt_sha 指向那一轮的装配

第 3 件事最容易被含糊过去：读到了但没塞进请求，等于没看见。
所以投递标记由「这一轮装配是否包含它」决定，不由「工具成功」决定。
"""

from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

from arbiter import Kernel, Principal, SqliteStore
from arbiter.composer import Composer
from arbiter.evidence import EvidenceView
from arbiter.tools import ToolCall, ToolOutcome
from bench import repo_agent
from bench.repo_agent import REPO_TEMPLATE, run_agent
from bench.repo_runner import run_task
from bench.repo_tasks import UNITS
from packs import repo
from packs.repo_exec import RepoTestExecutor, unittest_command
from packs.repo_git import GitWorktreeProjection
from packs.repo_tools import RepoTools

FIXED_UNITS = 'RATES = {"m": 1, "km": 1000}\n\n\ndef to_meters(value, unit):\n    return value * RATES[unit]\n'


class _PilotTransport:
    """先读目标模块，再提交提案；证据从上下文的「可引用事件」里取。"""

    def __init__(
        self, read_path: str = "src/units.py", patch_path: str = "src/units.py",
        purpose: str | None = "核对单位换算表",
    ) -> None:
        self.read_path = read_path
        self.patch_path = patch_path
        self.purpose = purpose
        self.requests: list[str] = []

    def complete(self, request):
        self.requests.append(request.prompt)
        if len(self.requests) == 1:
            call = {"action": "tool", "tool": "read_file", "args": {"path": self.read_path}}
            if self.purpose:
                call["purpose"] = self.purpose
            return json.dumps(call, ensure_ascii=False)
        found = re.search(r"\[可引用事件\] (evt_\d+)", request.prompt)
        evidence = [found.group(1)] if found else []
        return json.dumps(
            {
                "type": "write_files",
                "payload": {"files": [{"path": self.patch_path, "content": FIXED_UNITS}]},
                "evidence": evidence,
            },
            ensure_ascii=False,
        )


class ReadTraceTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="arbiter-trace-")
        self.root = Path(self._tmp.name)
        self.store = SqliteStore(self.root / "repo.db")
        for path, content in UNITS.baseline:
            self.store.append("file_written", {"path": path, "content": content})
        self.worktree = self.root / "worktree"
        self.kernel = Kernel(self.store, repo, projections=[GitWorktreeProjection(self.worktree)])
        self.executor = RepoTestExecutor(self.store, unittest_command(), timeout_s=120)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _run(self, transport) -> repo_agent.AgentRun:
        return run_agent(self.store, self.kernel, transport)


class PilotTests(ReadTraceTestCase):
    def test_read_reaches_the_next_request(self) -> None:
        transport = _PilotTransport()
        run = self._run(transport)

        self.assertEqual(run.rounds, 2, run.failure)
        self.assertEqual(len(run.trace.outcomes), 1)

        first = run.trace.outcomes[0]
        self.assertEqual(first.call.tool, "read_file")
        self.assertEqual(first.call.path, "src/units.py")
        self.assertEqual(first.status, "ok")
        self.assertGreater(first.version, 0)
        self.assertTrue(first.event_ids, "读取结果必须带可引用事件")

        # 第三件事：内容真的进了第二轮请求
        self.assertTrue(first.delivered, "读取没有被投递到下一轮")
        self.assertEqual(first.delivered_prompt_sha, run.assembly.prompt_sha)
        self.assertIn('"km": 100', transport.requests[1], "第二轮请求里没有读到的那份内容")
        self.assertIn("[可引用事件]", transport.requests[1])

    def test_final_proposal_only_touches_the_target_file(self) -> None:
        transport = _PilotTransport()
        run = self._run(transport)

        self.assertIsNotNone(run.proposal, run.failure)
        touched = {item["path"] for item in run.proposal.payload["files"]}
        self.assertEqual(touched, set(UNITS.must_touch), "提案越界改了别的文件")

        self.assertTrue(run.verdict.pending, str(run.verdict))
        verdict = self.kernel.run_ticket(run.verdict.ticket_id, self.executor)
        self.assertTrue(verdict.accepted, str(verdict))

        state = self.kernel.state()
        self.assertEqual(state.sha_of("src/legacy_units.py"), repo.blob_sha(
            dict(UNITS.baseline)["src/legacy_units.py"]
        ), "诱饵模块不该被改动")

    def test_reading_the_decoy_does_not_help(self) -> None:
        """读了相似模块、照着它改——提案会被冻结测试挡回来。"""
        transport = _PilotTransport(read_path="src/legacy_units.py", patch_path="src/legacy_units.py")
        run = self._run(transport)

        self.assertTrue(run.trace.outcomes[0].delivered)
        self.assertEqual(run.trace.outcomes[0].call.path, "src/legacy_units.py")

        verdict = self.kernel.run_ticket(run.verdict.ticket_id, self.executor)
        self.assertTrue(verdict.rejected, "改诱饵居然通过了判分")
        self.assertIn("fail", verdict.reason)


class PurposeTests(ReadTraceTestCase):
    def test_model_reported_purpose_is_recorded(self) -> None:
        """模型自述的读取目的可空，但要和读取、投递、改动放在一起可复盘。"""
        transport = _PilotTransport()
        run = self._run(transport)

        first = run.trace.outcomes[0]
        self.assertEqual(first.call.purpose, "核对单位换算表")
        self.assertEqual(first.trace()["purpose"], "核对单位换算表")

    def test_purpose_is_optional(self) -> None:
        transport = _PilotTransport(purpose=None)
        run = self._run(transport)
        self.assertIsNone(run.trace.outcomes[0].call.purpose)
        self.assertEqual(run.trace.outcomes[0].status, "ok")


class RoundRecordTests(ReadTraceTestCase):
    def test_each_round_is_recorded(self) -> None:
        """空读的题要靠逐轮决策解释：第一轮到底是要读，还是直接动手。"""
        run = self._run(_PilotTransport())

        actions = [item["action"] for item in run.decisions]
        self.assertEqual(actions, ["tool", "proposal"])
        self.assertEqual(run.decisions[0]["tool"], "read_file")
        self.assertEqual(run.decisions[0]["purpose"], "核对单位换算表")
        self.assertEqual(run.decisions[1]["included_reads"], [1])

    def test_rounds_and_proposal_land_in_the_record(self) -> None:
        record = run_task(UNITS, transport=_PilotTransport())

        self.assertEqual([item["action"] for item in record.rounds], ["tool", "proposal"])
        self.assertIn("src/units.py", record.proposed_paths)
        self.assertIn("km", record.proposal_preview)
        self.assertTrue(record.executor_detail, "通过的题也要留下回执诊断")

    def test_failure_keeps_what_the_model_actually_wrote(self) -> None:
        """失败时报「测试没过」没有用，得能看出改错在哪。"""
        record = run_task(
            UNITS,
            transport=_PilotTransport(
                read_path="src/legacy_units.py", patch_path="src/legacy_units.py"
            ),
        )

        self.assertEqual(record.status, "failed")
        # 越界在提交前就被任务声明的范围挡住，比等测试失败更早、更清楚
        self.assertEqual(record.error_code, "proposal_out_of_scope")
        self.assertEqual(record.proposed_paths, ("src/legacy_units.py",))
        self.assertIn("legacy", record.proposal_preview)
        self.assertIn("legacy", record.diagnostics)


class FeedbackTests(ReadTraceTestCase):
    def test_rejection_reason_is_fed_back_and_model_recovers(self) -> None:
        """被闸门拒了要把理由喂回去——否则模型下一轮拿到同一份上下文，只会重犯。"""
        import json

        class _RejectThenFix:
            def __init__(self) -> None:
                self.prompts: list[str] = []

            def complete(self, request):
                self.prompts.append(request.prompt)
                if "规则：" not in request.prompt:
                    return json.dumps(
                        {"type": "write_files", "payload": {"files": [
                            {"path": "tests/test_units.py", "content": "x=1\n"}]},
                         "evidence": []}
                    )
                return json.dumps(
                    {"type": "write_files", "payload": {"files": [
                        {"path": "src/units.py",
                         "content": 'RATES = {"m": 1, "km": 1000}\n\n\ndef to_meters(value, unit):\n    return value * RATES[unit]\n'}]},
                     "evidence": []}
                )

        transport = _RejectThenFix()
        record = run_task(UNITS, transport=transport)

        self.assertEqual(record.status, "passed", record.diagnostics)
        self.assertEqual(record.rejections, 1)
        self.assertEqual([item["action"] for item in record.rounds], ["proposal", "proposal"])
        note = transport.prompts[1]
        self.assertIn("规则：", note, "第二轮请求里必须带着拒稿理由")
        # 实测教训：只说「这份文件被拒」时模型会换一个测试文件再试，
        # 所以冻结类反馈必须说清是**规则**，并指明该改哪里
        self.assertIn("任何", note)
        self.assertIn("src/", note)

    def test_rejection_budget_is_bounded(self) -> None:
        """一直撞冻结测试：喂回去一次仍不改，就停，不要无限重试。"""
        import json

        class _AlwaysFrozen:
            def complete(self, request):
                return json.dumps(
                    {"type": "write_files", "payload": {"files": [
                        {"path": "tests/test_units.py", "content": "x=1\n"}]},
                     "evidence": []}
                )

        record = run_task(UNITS, transport=_AlwaysFrozen())

        self.assertEqual(record.status, "failed")
        self.assertEqual(record.error_code, "frozen_tests_touched")
        self.assertLessEqual(len(record.rounds), 3, "重试必须有上限")


class RoundBudgetTests(ReadTraceTestCase):
    def test_last_round_carries_a_wrap_up_notice(self) -> None:
        """读完四轮不提交：最后一轮至少要告诉模型「该交提案了」。"""
        import json

        class _AlwaysReads:
            def __init__(self) -> None:
                self.prompts: list[str] = []

            def complete(self, request):
                self.prompts.append(request.prompt)
                return json.dumps(
                    {"action": "tool", "tool": "list_files", "args": {}}
                )

        transport = _AlwaysReads()
        run = repo_agent.run_agent(self.store, self.kernel, transport, max_rounds=2)

        self.assertFalse(run.ok)
        self.assertIn("最后一轮", transport.prompts[-1])
        self.assertEqual(len(transport.prompts), 2)


class ProposalIdentityTests(ReadTraceTestCase):
    def test_id_is_derived_from_content_not_prompt(self) -> None:
        """重提换了内容就该是一个新申请；原样再提交才叫重复。

        控制组的重提之所以被提前拦掉，是因为 id 从 prompt 派生——
        没有反馈文案时 prompt 不变，派生 id 也不变。
        """
        import json

        from arbiter.composer import Composer
        from arbiter.evidence import EvidenceView, ResolvedTask
        from arbiter.reasoner import Reasoner
        from arbiter.models import Principal
        from bench.scripted_model import ScriptedTransport

        view = EvidenceView.build(
            self.store, repo, Principal("dev"), self.store.head_seq()
        )
        assembly = Composer(repo, REPO_TEMPLATE).assemble(
            ResolvedTask("fix", {"goal": "x"}), view, self.kernel.state()
        )

        def pid(content: str) -> str:
            payload = {"type": "write_files", "payload": {"files": [
                {"path": "src/units.py", "content": content}]}, "evidence": []}
            outcome = Reasoner(ScriptedTransport([json.dumps(payload)]), max_attempts=1).reason(assembly)
            return outcome.proposal.proposal_id

        self.assertEqual(pid("A"), pid("A"), "同内容必须同 id（幂等语义）")
        self.assertNotEqual(pid("A"), pid("B"), "换内容必须换 id，否则重提走不到实质校验")

    def test_substantive_rejection_survives_a_duplicate_retry(self) -> None:
        """重提原样再交会被判重复；归类要取**第一条**理由，别被盖掉。"""
        import json

        class _AlwaysSameFrozen:
            def complete(self, request):
                return json.dumps(
                    {"type": "write_files", "payload": {"files": [
                        {"path": "tests/test_units.py", "content": "x=1\n"}]},
                     "evidence": []}
                )

        record = run_task(UNITS, transport=_AlwaysSameFrozen())

        self.assertEqual(record.error_code, "frozen_tests_touched")
        self.assertEqual(record.rejections, 2, "第一次被拒 + 原样重提被判重复")
        self.assertIn("冻结", str(record.first_rejection.get("reason")))


class TwoPhaseDeliveryTests(ReadTraceTestCase):
    def test_staged_but_not_delivered_when_endpoint_never_answers(self) -> None:
        """装配成功、请求发出，但端点没给响应——只能算「已装入」，不能算看见。"""
        from bench.scripted_model import TransportFailure

        class _FailAfterRead:
            def __init__(self) -> None:
                self.calls = 0

            def complete(self, request):
                self.calls += 1
                if self.calls == 1:
                    return json.dumps(
                        {"action": "tool", "tool": "read_file", "args": {"path": "src/units.py"}}
                    )
                raise TransportFailure("端点无响应")

        run = repo_agent.run_agent(self.store, self.kernel, _FailAfterRead(), max_attempts=1)

        self.assertFalse(run.ok)
        first = run.trace.outcomes[0]
        self.assertTrue(first.staged, "装配成功后应当记为已装入")
        self.assertFalse(first.delivered, "端点没响应就不该确认投递")
        self.assertEqual(first.delivered_evidence, ())


class DeliverySemanticsTests(ReadTraceTestCase):
    def test_read_marked_delivered_only_if_it_fits(self) -> None:
        """读取被预算裁掉时，不能记成「模型看见过」。"""
        dev = Principal("dev")
        view = EvidenceView.build(self.store, repo, dev, self.store.head_seq())
        state = self.kernel.state()

        tools = RepoTools(self.store, dev, self.store.head_seq())
        outcome = tools.execute(ToolCall(1, "read_file", {"path": "src/units.py"}))
        self.assertEqual(outcome.status, "ok")

        huge = Composer(repo, REPO_TEMPLATE, budget=120, reserve=40)
        from arbiter.evidence import ResolvedTask

        assembly = huge.assemble(ResolvedTask("fix", {"goal": "x"}), view, state, tool_results=[outcome])
        self.assertNotIn(1, assembly.tool_calls_included, "预算装不下时不该算投递")

        roomy = Composer(repo, REPO_TEMPLATE, budget=4096, reserve=200)
        big = roomy.assemble(ResolvedTask("fix", {"goal": "x"}), view, state, tool_results=[outcome])
        self.assertIn(1, big.tool_calls_included, "预算充足时应当投递")

    def test_read_event_becomes_citable_evidence(self) -> None:
        dev = Principal("dev")
        view = EvidenceView.build(self.store, repo, dev, self.store.head_seq())
        tools = RepoTools(self.store, dev, self.store.head_seq())
        outcome = tools.execute(ToolCall(1, "read_file", {"path": "src/units.py"}))

        assembly = Composer(repo, REPO_TEMPLATE, budget=4096, reserve=200).assemble(
            __import__("arbiter.evidence", fromlist=["ResolvedTask"]).ResolvedTask(
                "fix", {"goal": "x"}
            ),
            view,
            self.kernel.state(),
            tool_results=[outcome],
        )

        self.assertTrue(set(outcome.event_ids) <= assembly.evidence_ids, "读到的内容不能被引用")
        self.assertIn(outcome.event_ids[0], assembly.prompt_text)


if __name__ == "__main__":
    unittest.main()
