"""W2 · 留档与幂等入口。

两条与安全直接相关的性质：

    1. **被拒的提案也要留档** —— 只存成功日志的系统做不了安全分析：
       谁在反复试探边界、哪类提案集中被拦，全都看不见。
    2. **重复的 proposal_id 被拒绝** —— 这是 ADR-013 幂等的前身。
       W2 只做到「不重复写入」，完整的「重试返回原结果」留到 W4。
"""

from __future__ import annotations

import unittest

from .support import KernelFixture


class ProposalAuditTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = KernelFixture()

    def tearDown(self) -> None:
        self.fx.close()

    def test_rejected_proposal_is_recorded(self) -> None:
        self.fx.propose(self.fx.boris, "withdraw", {"account": "x", "amount": 1})
        record = self.fx.store.get_proposal("prop_001")
        self.assertIsNotNone(record, "被拒的提案必须留档")
        self.assertEqual(record["status"], "rejected")
        self.assertEqual(record["layer"], "s1")
        self.assertEqual(record["principal"], "boris")

    def test_accepted_proposal_is_recorded(self) -> None:
        self.fx.propose(self.fx.ada, "open_account", {"account": "ada"})
        record = self.fx.store.get_proposal("prop_001")
        self.assertEqual(record["status"], "accepted")
        self.assertEqual(record["principal"], "ada")
        self.assertEqual(record["proposal_type"], "open_account")

    def test_duplicate_proposal_id_is_rejected(self) -> None:
        first = self.fx.propose(
            self.fx.ada, "open_account", {"account": "ada"}, proposal_id="prop_same"
        )
        self.assertTrue(first.accepted, str(first))
        before = self.fx.event_count()

        second = self.fx.propose(
            self.fx.ada, "deposit", {"account": "ada", "amount": 5}, proposal_id="prop_same"
        )
        self.assertTrue(second.rejected, str(second))
        self.assertEqual(second.layer, "s0")
        self.assertIn("重复", second.reason)
        self.assertEqual(self.fx.event_count(), before, "重复提案不应写入任何事件")

        # 原始记录没有被第二次尝试覆盖
        record = self.fx.store.get_proposal("prop_same")
        self.assertEqual(record["proposal_type"], "open_account")

    def test_ticket_is_bound_to_proposal_id(self) -> None:
        verdict = self.fx.propose(
            self.fx.ada,
            "attested_deposit",
            {"account": "ada", "amount": 1, "attested_by": "auditor"},
            proposal_id="prop_ticket",
            evidence=(),
        )
        # 账户还不存在 → 影子推演失败，先开户
        self.assertTrue(verdict.rejected, str(verdict))

        self.fx.propose(self.fx.ada, "open_account", {"account": "ada"})
        verdict = self.fx.propose(
            self.fx.ada,
            "attested_deposit",
            {"account": "ada", "amount": 1, "attested_by": "auditor"},
            proposal_id="prop_ticket2",
        )
        self.assertTrue(verdict.pending, str(verdict))
        self.assertEqual(verdict.ticket_id, "tkt_prop_ticket2")

        ticket = self.fx.store.get_ticket(verdict.ticket_id)
        self.assertEqual(ticket.proposal_id, "prop_ticket2")
        self.assertEqual(ticket.based_on_version, self.fx.version)


if __name__ == "__main__":
    unittest.main()
