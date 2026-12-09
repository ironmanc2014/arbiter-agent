"""W3 · 装配器与「必需证据」接口的两条关键用例。

这两条是接口的验收标准，不是功能的补充说明：

    A. 预算吃紧时，**可见的早期必需证据仍然必须保留**——否则「钉死必需证据」这条规则没有意义
    B. 必需证据不在感知域时，**停止装配**，且不把该证据写进请求

B 有两种成因，都要挡：领域包如实说「我看不到」（insufficient），
以及领域包返回了一个视图里根本不存在的 ID（out_of_scope）——后一种是越权或 bug。
"""

from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path

from arbiter import Kernel, Principal, Proposal, SqliteStore
from arbiter.composer import Composer, PromptTemplate
from arbiter.evidence import (
    EvidenceInsufficient,
    EvidenceResolved,
    EvidenceView,
)
from bench.ledger_session import build_live
from packs import ledger

TEMPLATE = PromptTemplate(
    system="你是操作代理，只能提交提案，不能直接改状态。",
    tools="可用：check_balance(account)、recall(event_ids)。提案类型：deposit / withdraw / annotate。",
    contract='输出 JSON：{"proposal_id","type","payload","evidence":[...]}。',
)


class EvidenceIntegrityTests(unittest.TestCase):
    """被预算裁掉的段，其事件 ID 不得留在 `evidence_ids` 里。

    这是一次真实缺陷的钉子：历史涨到 200 条时，仓库域有 189 个、世界域有 192 个
    ID 留在 `evidence_ids`，正文却不在请求中——模型可以引用自己没看见的事件。
    根因是登记 ID 与预算复核的顺序反了：先 `included.add()` 再 `pop()`。
    """

    def test_trimmed_events_are_not_citable(self) -> None:
        live = build_live(200)
        try:
            state = live.kernel.state()
            view = EvidenceView.build(
                live.store, ledger, Principal("ada"), live.store.head_seq()
            )
            # 预算紧到必须裁掉大量历史
            assembly = Composer(ledger, TEMPLATE, budget=600, reserve=400).assemble(
                ledger.resolve_task("top_up", account="ada", target=200), view, state
            )

            self.assertGreater(assembly.dropped_lines, 0, "这条用例必须真的触发裁剪")
            present = set(re.findall(r"evt_\d+", assembly.prompt_text))
            orphan = sorted(assembly.evidence_ids - present)
            self.assertEqual(orphan, [], f"这些 ID 没有正文却被标成可引用：{orphan[:5]}…")
        finally:
            live.close()

    def test_surviving_events_stay_citable(self) -> None:
        """修完之后不能矫枉过正：真的进了请求的事件必须仍然可引用。"""
        live = build_live(200)
        try:
            state = live.kernel.state()
            view = EvidenceView.build(
                live.store, ledger, Principal("ada"), live.store.head_seq()
            )
            assembly = Composer(ledger, TEMPLATE, budget=600, reserve=400).assemble(
                ledger.resolve_task("top_up", account="ada", target=200), view, state
            )
            present = set(re.findall(r"evt_\d+", assembly.prompt_text))
            self.assertTrue(assembly.evidence_ids, "装配总该有可引用证据")
            self.assertTrue(assembly.evidence_ids <= present)
        finally:
            live.close()


class _RoguePack:
    """模拟领域包返回视图里不存在的 ID——越权或 bug 都会长成这样。"""

    def __init__(self, real) -> None:
        self.real = real

    def required_evidence(self, task, view):
        return EvidenceResolved(frozenset({"evt_999999"}), "伪造的必需证据")

    def render_task(self, task):
        return self.real.render_task(task)

    def render_event(self, event):
        return self.real.render_event(event)

    def authority_text(self, principal):
        return self.real.authority_text(principal)

    def state_text(self, state):
        return self.real.state_text(state)


class AssemblyTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.live = build_live(50)
        self.state = self.live.kernel.state()
        self.view = EvidenceView.build(
            self.live.store, ledger, Principal("ada"), self.live.store.head_seq()
        )
        self.composer = Composer(ledger, TEMPLATE, budget=900, reserve=400)

    def tearDown(self) -> None:
        self.live.close()


class TightBudgetKeepsEarlyEvidenceTests(AssemblyTestCase):
    """用例 A：预算吃紧，早期必需证据必须还在。"""

    def test_tight_budget_keeps_first_deposit(self) -> None:
        task = ledger.resolve_task("top_up", account="ada", target=200)
        requirement = ledger.required_evidence(task, self.view)
        self.assertIsInstance(requirement, EvidenceResolved)
        first_deposit = next(iter(requirement.event_ids))

        assembly = self.composer.assemble(task, self.view, self.state)

        self.assertEqual(assembly.status, "ok", str(assembly))
        self.assertIn(first_deposit, assembly.required_ids)
        self.assertIn(first_deposit, assembly.prompt_text, "早期必需证据没能进入请求")

        # 它必须在**必需段**里：靠可选池的运气留下来，和钉死是两回事
        kinds = {s.name: s.kind for s in assembly.segments}
        self.assertEqual(kinds[f"evidence_{first_deposit}"], "mandatory")

        # 预算确实吃紧：历史被裁掉了
        self.assertGreater(assembly.dropped_lines, 0, "预算没有生效，这个用例没测到东西")
        self.assertLessEqual(assembly.total_tokens + assembly.reserve, assembly.budget)

    def test_loose_budget_fits_everything(self) -> None:
        """对照组：预算够大时一行都不裁——证明上面的裁剪是预算造成的。"""
        task = ledger.resolve_task("top_up", account="ada", target=200)
        loose = Composer(ledger, TEMPLATE, budget=8000, reserve=400).assemble(
            task, self.view, self.state
        )
        self.assertEqual(loose.status, "ok")
        self.assertEqual(loose.dropped_lines, 0)
        self.assertGreater(loose.total_tokens, 1000)


class OutOfScopeEvidenceTests(AssemblyTestCase):
    """用例 B：必需证据不在感知域 → 停止装配，不写进请求。"""

    def test_pack_returning_unknown_id_stops_assembly(self) -> None:
        rogue = Composer(_RoguePack(ledger), TEMPLATE, budget=900, reserve=400)
        task = ledger.resolve_task("top_up", account="ada", target=200)

        assembly = rogue.assemble(task, self.view, self.state)

        self.assertEqual(assembly.status, "out_of_scope", str(assembly))
        self.assertFalse(assembly.sendable)
        self.assertEqual(assembly.segments, (), "中止的装配不得产出任何段落")
        self.assertEqual(assembly.prompt_text, "")
        self.assertNotIn("evt_999999", assembly.prompt_text)
        self.assertIn("感知域", assembly.reason)

    def test_hidden_gap_yields_insufficient_evidence(self) -> None:
        """真实成因：账户历史里夹着别人造成的、你看不见的事件。

        这正是「余额构成」最危险的情形——用看得见的那部分算，会得到一个
        看起来很像真的、但是错的余额。系统必须拒绝，而不是安静地算错。
        """
        with tempfile.TemporaryDirectory(prefix="arbiter-w3-") as tmp:
            store = SqliteStore(Path(tmp) / "gap.db")
            try:
                kernel = Kernel(store, ledger)
                ada, boris = Principal("ada"), Principal("boris")
                kernel.propose(ada, Proposal("g1", "open_account", {"account": "ada"}))
                kernel.propose(
                    boris, Proposal("g2", "deposit", {"account": "ada", "amount": 999})
                )
                kernel.propose(ada, Proposal("g3", "deposit", {"account": "ada", "amount": 10}))

                view = EvidenceView.build(store, ledger, ada, store.head_seq())
                self.assertFalse(view.is_complete(1), "视图里应当出现断档")

                task = ledger.resolve_task("explain_balance", account="ada")
                requirement = ledger.required_evidence(task, view)
                self.assertIsInstance(requirement, EvidenceInsufficient)
                self.assertIn("不可见", requirement.reason)

                assembly = Composer(ledger, TEMPLATE, budget=2048, reserve=400).assemble(
                    task, view, kernel.state()
                )
                self.assertEqual(assembly.status, "insufficient_evidence", str(assembly))
                self.assertEqual(assembly.segments, ())
                self.assertFalse(assembly.sendable)
            finally:
                store.close()

    def test_visible_history_still_resolves(self) -> None:
        """对照：同一个任务，历史完整时必须能解析出来。"""
        task = ledger.resolve_task("explain_balance", account="ada")
        requirement = ledger.required_evidence(task, self.view)
        self.assertIsInstance(requirement, EvidenceResolved)
        self.assertEqual(len(requirement.event_ids), 50)


class MandatoryBudgetTests(AssemblyTestCase):
    def test_over_budget_reports_instead_of_truncating(self) -> None:
        """必需段放不下时，返回 over_budget，**不砍证据**。"""
        tight = Composer(ledger, TEMPLATE, budget=200, reserve=150)
        task = ledger.resolve_task("top_up", account="ada", target=200)

        assembly = tight.assemble(task, self.view, self.state)

        self.assertEqual(assembly.status, "over_budget", str(assembly))
        self.assertFalse(assembly.sendable)
        self.assertGreater(len(assembly.segments), 0, "要保留段落供诊断")
        self.assertIn("拆任务", assembly.reason)

    def test_empty_requirement_is_resolved_not_insufficient(self) -> None:
        """开户不需要任何历史证据——空集合是「没事可引」，不是「证据不足」。"""
        task = ledger.resolve_task("open_account", account="carol")
        requirement = ledger.required_evidence(task, self.view)
        self.assertIsInstance(requirement, EvidenceResolved)
        self.assertEqual(requirement.event_ids, frozenset())

        assembly = self.composer.assemble(task, self.view, self.state)
        self.assertEqual(assembly.status, "ok")
        self.assertEqual(assembly.required_ids, frozenset())
        self.assertFalse(any(s.name.startswith("evidence_") for s in assembly.segments))


class ReceiptTests(AssemblyTestCase):
    def test_receipt_rebuilds_the_same_prompt(self) -> None:
        task = ledger.resolve_task("top_up", account="ada", target=200)
        assembly = self.composer.assemble(task, self.view, self.state)

        self.assertTrue(assembly.rebuild_ok())
        self.assertEqual(assembly.principal, "ada")
        self.assertEqual(assembly.head_seq, self.view.head_seq)
        self.assertGreater(len(assembly.receipt), 6)

    def test_receipt_pins_the_log_position(self) -> None:
        """回执要指向明确的日志位置，而不是「大概那个时间点的历史」。"""
        task = ledger.resolve_task("top_up", account="ada", target=200)
        assembly = self.composer.assemble(task, self.view, self.state)
        self.assertIsInstance(assembly.head_seq, int)
        self.assertGreater(assembly.head_seq, 0)
        self.assertEqual(assembly.head_seq, self.view.head_seq)


if __name__ == "__main__":
    unittest.main()
