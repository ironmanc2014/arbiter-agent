"""W4 · S4a：固定提案 → 真实执行 → 绑定回执 → S4b 判定。

三种结果走**同一条路**：成功、检查失败、执行超时。执行器只产出状态不同的回执，
判定权始终在 S4b——否则「准入只有一个关卡」这句话就不成立了。

回执必须绑基线。没有基线的回执，无法证明它跑在这份提案的前提上，等同于没有回执。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

from arbiter.executor import CheckSpec, SubprocessExecutor
from arbiter.models import Receipt

from .support import KernelFixture

_ROOT = Path(__file__).resolve().parent.parent
_CHECK = _ROOT / "scripts" / "checks" / "attestation_check.py"


def check_executor(timeout_s: float = 10.0) -> SubprocessExecutor:
    return SubprocessExecutor(CheckSpec((sys.executable, str(_CHECK)), timeout_s=timeout_s))


def sleepy_executor() -> SubprocessExecutor:
    return SubprocessExecutor(
        CheckSpec((sys.executable, "-c", "import time; time.sleep(5)"), timeout_s=0.3)
    )


class ExecutorReceiptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = KernelFixture()
        self.fx.propose(self.fx.ada, "open_account", {"account": "ada"})

    def tearDown(self) -> None:
        self.fx.close()

    def _pending(self, amount: int = 500):
        verdict = self.fx.propose(
            self.fx.ada,
            "attested_deposit",
            {"account": "ada", "amount": amount, "attested_by": "auditor"},
        )
        self.assertTrue(verdict.pending, str(verdict))
        return self.fx.store.get_ticket(verdict.ticket_id), verdict.ticket_id

    def test_pass_receipt(self) -> None:
        ticket, _ = self._pending(500)
        receipt = check_executor().run(ticket, bind_fields=("account", "amount", "attested_by"))

        self.assertEqual(receipt.status, "pass")
        self.assertEqual(receipt.kind, "attestation")
        self.assertEqual(receipt.binds, {"account": "ada", "amount": 500, "attested_by": "auditor"})
        self.assertEqual(receipt.baseline_version, ticket.based_on_version)
        self.assertIn("env=", receipt.detail)

    def test_fail_receipt(self) -> None:
        ticket, _ = self._pending(5000)  # 超出见证范围
        receipt = check_executor().run(ticket, bind_fields=("account", "amount", "attested_by"))

        self.assertEqual(receipt.status, "fail")
        self.assertIn("超出见证范围", receipt.detail)

    def test_timeout_receipt(self) -> None:
        ticket, _ = self._pending(500)
        receipt = sleepy_executor().run(ticket, bind_fields=("account", "amount", "attested_by"))

        self.assertEqual(receipt.status, "timeout")
        self.assertIn("未返回", receipt.detail)


class RunTicketPipelineTests(unittest.TestCase):
    """S4a + S4b 的合流：三条结果都经过同一个判定点。"""

    def setUp(self) -> None:
        self.fx = KernelFixture()
        self.fx.propose(self.fx.ada, "open_account", {"account": "ada"})

    def tearDown(self) -> None:
        self.fx.close()

    def _pending(self, amount: int = 500):
        verdict = self.fx.propose(
            self.fx.ada,
            "attested_deposit",
            {"account": "ada", "amount": amount, "attested_by": "auditor"},
        )
        self.assertTrue(verdict.pending, str(verdict))
        return verdict.ticket_id

    def test_pass_commits_the_change(self) -> None:
        ticket_id = self._pending(500)
        events_before = self.fx.event_count()

        verdict = self.fx.kernel.run_ticket(ticket_id, check_executor())

        self.assertTrue(verdict.accepted, str(verdict))
        self.assertEqual(verdict.layer, "s4b")
        self.assertEqual(self.fx.event_count(), events_before + 1)
        self.assertEqual(dict(self.fx.state.accounts)["ada"], 500)

        last = self.fx.store.events()[-1]
        self.assertEqual(last.admission.layer, "s4b")
        self.assertIsNotNone(last.admission.receipt_id)
        self.assertEqual(self.fx.store.get_ticket(ticket_id).status, "completed")

    def test_test_failure_blocks_without_consuming_ticket(self) -> None:
        ticket_id = self._pending(5000)
        events_before = self.fx.event_count()

        verdict = self.fx.kernel.run_ticket(ticket_id, check_executor())

        self.assertTrue(verdict.rejected, str(verdict))
        self.assertEqual(verdict.layer, "s4a")
        self.assertIn("fail", verdict.reason)
        self.assertEqual(self.fx.event_count(), events_before, "被拒却写了事件")
        self.assertTrue(
            self.fx.store.get_ticket(ticket_id).is_pending, "失败的检查不应消耗票据"
        )

    def test_timeout_blocks_without_consuming_ticket(self) -> None:
        ticket_id = self._pending(500)

        verdict = self.fx.kernel.run_ticket(ticket_id, sleepy_executor())

        self.assertTrue(verdict.rejected, str(verdict))
        self.assertIn("timeout", verdict.reason)
        self.assertTrue(self.fx.store.get_ticket(ticket_id).is_pending)

    def test_stale_ticket_is_caught_before_execution(self) -> None:
        """世界已经往前走了，就别再浪费一次沙箱执行。"""
        ticket_id = self._pending(500)
        self.fx.propose(self.fx.ada, "deposit", {"account": "ada", "amount": 1})

        executor = check_executor()
        verdict = self.fx.kernel.run_ticket(ticket_id, executor)

        self.assertTrue(verdict.rejected, str(verdict))
        self.assertIn("陈旧", verdict.reason)
        self.assertEqual(executor.runs, 0, "陈旧票据不该触发执行")

    def test_receipt_without_baseline_is_rejected(self) -> None:
        """没有基线绑定的回执等同于没有回执。"""
        ticket_id = self._pending(500)
        ticket = self.fx.store.get_ticket(ticket_id)

        naked = Receipt(
            receipt_id="rcpt_naked",
            kind="attestation",
            binds={"account": "ada", "amount": 500, "attested_by": "auditor"},
            status="pass",
            baseline_version=None,
        )
        verdict = self.fx.kernel.attach_receipt(ticket_id, naked)

        self.assertTrue(verdict.rejected, str(verdict))
        self.assertIn("基线", verdict.reason)
        self.assertTrue(ticket.is_pending)


if __name__ == "__main__":
    unittest.main()
