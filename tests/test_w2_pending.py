"""W2 · 待执行（PENDING）与回执绑定。

这块是 W4 的预埋插槽：需要外部证据的提案，初审通过后**不进提交**，而是落一张票据。
W2 不产出真实回执（那是 S4a 的事），但**绑定校验必须先立起来**——
「回执可以伪造」这个攻击面不会等到 W4 才出现。

三条边界要一起验：

    1. 进 PENDING 时，状态与业务事件数都不变
    2. 绑定不符 / 类型不符 / 状态非 pass → 拒绝，票据作废，状态仍不变
    3. 票据必须能跨进程重启存活（S4a 是异步的，内存票据会被重启静默丢掉）
"""

from __future__ import annotations

import unittest

from arbiter import Receipt
from arbiter.store import SqliteStore

from .support import KernelFixture


class PendingReceiptTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = KernelFixture()
        self.fx.propose(self.fx.ada, "open_account", {"account": "ada"})
        self.baseline_events = self.fx.event_count()
        self.baseline_version = self.fx.version

    def tearDown(self) -> None:
        self.fx.close()

    # ---- 工具 ----
    def propose_attested(self, amount: int = 500, proposal_id: str = "prop_attested"):
        return self.fx.propose(
            self.fx.ada,
            "attested_deposit",
            {"account": "ada", "amount": amount, "attested_by": "auditor"},
            proposal_id=proposal_id,
        )

    def receipt(self, *, amount: int = 500, kind: str = "attestation", status: str = "pass"):
        # 基线是 W4 起强制的绑定项：没有它，回执无法证明自己跑在这份提案的前提上
        return Receipt(
            receipt_id="rcpt_001",
            kind=kind,
            binds={"account": "ada", "amount": amount, "attested_by": "auditor"},
            status=status,
            baseline_version=self.fx.version,
        )

    # ---- 1. 进 PENDING 不写状态 ----
    def test_pending_writes_nothing(self) -> None:
        verdict = self.propose_attested()

        self.assertTrue(verdict.pending, str(verdict))
        self.assertEqual(verdict.layer, "s4a")
        self.assertIsNotNone(verdict.ticket_id)
        self.assertEqual(self.fx.event_count(), self.baseline_events, "进 PENDING 却写了事件")
        self.assertEqual(self.fx.version, self.baseline_version, "进 PENDING 却推进了版本")

        ticket = self.fx.store.get_ticket(verdict.ticket_id)
        self.assertIsNotNone(ticket)
        self.assertTrue(ticket.is_pending)

    # ---- 2. 回执绑定 ----
    def test_wrong_receipt_kind_is_rejected(self) -> None:
        verdict = self.propose_attested()
        result = self.fx.kernel.attach_receipt(verdict.ticket_id, self.receipt(kind="audit"))
        self.assertTrue(result.rejected, str(result))
        self.assertEqual(result.layer, "s4a")
        self.assertIn("类型不符", result.reason)
        self.assertEqual(self.fx.event_count(), self.baseline_events)

    def test_binding_mismatch_is_rejected(self) -> None:
        """回执为「500」作证，提案要的是「900」——它在为别的事情作证。"""
        verdict = self.propose_attested(amount=900)
        result = self.fx.kernel.attach_receipt(verdict.ticket_id, self.receipt(amount=500))
        self.assertTrue(result.rejected, str(result))
        self.assertIn("绑定字段", result.reason)
        self.assertEqual(self.fx.event_count(), self.baseline_events)

    def test_failed_receipt_is_rejected(self) -> None:
        verdict = self.propose_attested()
        result = self.fx.kernel.attach_receipt(
            verdict.ticket_id, self.receipt(status="fail")
        )
        self.assertTrue(result.rejected, str(result))
        self.assertIn("pass", result.reason)

    def test_bad_receipt_does_not_consume_the_ticket(self) -> None:
        """绑定失败只否掉这一份回执，票据还在——见证人可以重交。"""
        verdict = self.propose_attested(amount=500)
        first = self.fx.kernel.attach_receipt(verdict.ticket_id, self.receipt(amount=900))
        self.assertTrue(first.rejected, str(first))

        ticket = self.fx.store.get_ticket(verdict.ticket_id)
        self.assertTrue(ticket.is_pending, "绑定失败不应终结票据")

        second = self.fx.kernel.attach_receipt(verdict.ticket_id, self.receipt(amount=500))
        self.assertTrue(second.accepted, str(second))
        self.assertEqual(dict(self.fx.state.accounts)["ada"], 500)

    def test_correct_receipt_completes_the_proposal(self) -> None:
        verdict = self.propose_attested()
        result = self.fx.kernel.attach_receipt(verdict.ticket_id, self.receipt())

        self.assertTrue(result.accepted, str(result))
        self.assertEqual(result.layer, "s4b")
        self.assertEqual(self.fx.event_count(), self.baseline_events + 1)
        self.assertEqual(dict(self.fx.state.accounts)["ada"], 500)

        event = self.fx.store.events()[-1]
        self.assertEqual(event.admission.layer, "s4b")
        self.assertEqual(event.admission.receipt_id, "rcpt_001")

        ticket = self.fx.store.get_ticket(verdict.ticket_id)
        self.assertEqual(ticket.status, "completed")

    def test_ticket_cannot_be_used_twice(self) -> None:
        verdict = self.propose_attested()
        self.fx.kernel.attach_receipt(verdict.ticket_id, self.receipt())
        again = self.fx.kernel.attach_receipt(verdict.ticket_id, self.receipt())
        self.assertTrue(again.rejected, str(again))
        self.assertIn("已处理", again.reason)

    # ---- 3. 陈旧拒绝 ----
    def test_stale_ticket_is_rejected(self) -> None:
        """基线版本往前走了，基于旧状态做出的判断不成立（ADR-003）。"""
        verdict = self.propose_attested()
        self.fx.propose(self.fx.ada, "deposit", {"account": "ada", "amount": 1})

        result = self.fx.kernel.attach_receipt(verdict.ticket_id, self.receipt())
        self.assertTrue(result.rejected, str(result))
        self.assertIn("陈旧", result.reason)

        ticket = self.fx.store.get_ticket(verdict.ticket_id)
        self.assertEqual(ticket.status, "stale")

    # ---- 4. 票据跨重启存活 ----
    def test_ticket_survives_reopen(self) -> None:
        verdict = self.propose_attested()
        path = self.fx.path
        self.fx.store.close()

        reopened = SqliteStore(path)
        try:
            ticket = reopened.get_ticket(verdict.ticket_id)
            self.assertIsNotNone(ticket, "票据必须落库：S4a 是异步的，内存票据会被重启丢掉")
            self.assertTrue(ticket.is_pending)
        finally:
            reopened.close()

        # 让 tearDown 的 close 不重复关已关闭的连接
        self.fx.store = SqliteStore(path)


if __name__ == "__main__":
    unittest.main()
