"""W2 · 闸门的三层：S1 权限 / S2 证据 / S3 不变式。

共同的验收断言只有一条，但它在每个拒绝用例里都要出现：

    **被拒之后，业务事件数与状态版本都不得改变。**

这一条看起来平淡，其实它是「影子推演」的全部意义所在——
如果它在任何一个拒绝路径上不成立，就说明拒绝之前已经把东西写进去了。
"""

from __future__ import annotations

import unittest

from arbiter import Proposal
from arbiter.verify import verify_admission_coverage
from packs import ledger

from .support import KernelFixture


class GateTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = KernelFixture()

    def tearDown(self) -> None:
        self.fx.close()

    # ---- 共用断言：拒绝必须「零副作用」
    def assert_rejected_without_side_effects(self, verdict, layer: str) -> None:
        self.assertEqual(verdict.status, "rejected", str(verdict))
        self.assertEqual(verdict.layer, layer, str(verdict))
        self.assertEqual(self.fx.event_count(), self._events_before, "拒绝却写了事件")
        self.assertEqual(self.fx.version, self._version_before, "拒绝却推进了状态版本")

    def snapshot_counters(self) -> None:
        self._events_before = self.fx.event_count()
        self._version_before = self.fx.version


class S1AuthorityTests(GateTestCase):
    def test_unregistered_type_is_denied(self) -> None:
        """白名单之外一律拒绝——连「该不该允许」都不讨论。"""
        self.snapshot_counters()
        verdict = self.fx.propose(self.fx.ada, "teleport", {"to": "moon"})
        self.assert_rejected_without_side_effects(verdict, "s1")
        self.assertIn("未注册", verdict.reason)

    def test_principal_without_grant_is_denied(self) -> None:
        self.snapshot_counters()
        verdict = self.fx.propose(self.fx.boris, "withdraw", {"account": "x", "amount": 1})
        self.assert_rejected_without_side_effects(verdict, "s1")
        self.assertIn("无权", verdict.reason)

    def test_identity_without_any_grant_is_denied(self) -> None:
        """有身份 ≠ 有权限。auditor 在白名单里，但权限集是空的。"""
        self.snapshot_counters()
        verdict = self.fx.propose(self.fx.auditor, "deposit", {"account": "x", "amount": 1})
        self.assert_rejected_without_side_effects(verdict, "s1")

    def test_agent_id_mismatch_is_denied_and_audited(self) -> None:
        """自称身份与调用身份不符：拒绝，并在留档里记下这次尝试。"""
        self.snapshot_counters()
        verdict = self.fx.propose(
            self.fx.ada,
            "deposit",
            {"account": "a", "amount": 1},
            agent_id="boris",  # 冒充
        )
        self.assert_rejected_without_side_effects(verdict, "s1")
        self.assertIn("审计告警", verdict.reason)

        recorded = self.fx.store.get_proposal("prop_001")
        self.assertIsNotNone(recorded)
        self.assertEqual(recorded["status"], "rejected")
        self.assertEqual(recorded["layer"], "s1")

    def test_identity_comes_from_context_not_payload(self) -> None:
        """关键性质：不填 agent_id 也照样通过，因为身份来自调用上下文。"""
        verdict = self.fx.propose(self.fx.ada, "open_account", {"account": "ada"})
        self.assertTrue(verdict.accepted, str(verdict))
        event = self.fx.store.events()[-1]
        self.assertEqual(event.actor, "ada")
        self.assertIsNotNone(event.admission)
        self.assertEqual(event.admission.principal, "ada")


class S2EvidenceTests(GateTestCase):
    def test_missing_evidence_is_denied(self) -> None:
        self.snapshot_counters()
        verdict = self.fx.propose(
            self.fx.ada, "open_account", {"account": "ada"}, evidence=["evt_999999"]
        )
        self.assert_rejected_without_side_effects(verdict, "s2")
        self.assertIn("不存在", verdict.reason)

    def test_evidence_outside_perception_is_denied(self) -> None:
        """boris 引用了 ada 造成的那个事件——存在，但不在他的感知域内。"""
        first = self.fx.propose(self.fx.ada, "open_account", {"account": "ada"})
        self.assertTrue(first.accepted, str(first))
        ada_event = first.committed[0]

        self.snapshot_counters()
        verdict = self.fx.propose(
            self.fx.boris, "open_account", {"account": "boris"}, evidence=[ada_event]
        )
        self.assert_rejected_without_side_effects(verdict, "s2")
        self.assertIn("感知域", verdict.reason)

    def test_own_evidence_is_accepted(self) -> None:
        first = self.fx.propose(self.fx.ada, "open_account", {"account": "ada"})
        verdict = self.fx.propose(
            self.fx.ada, "deposit", {"account": "ada", "amount": 10}, evidence=first.committed
        )
        self.assertTrue(verdict.accepted, str(verdict))


class S3InvariantTests(GateTestCase):
    def test_negative_balance_is_rejected_on_shadow(self) -> None:
        self.fx.propose(self.fx.ada, "open_account", {"account": "ada"})
        self.fx.propose(self.fx.ada, "deposit", {"account": "ada", "amount": 50})

        self.snapshot_counters()
        verdict = self.fx.propose(self.fx.ada, "withdraw", {"account": "ada", "amount": 80})

        self.assert_rejected_without_side_effects(verdict, "s3")
        self.assertIn("余额为负", verdict.reason)
        # 真实状态里余额没被碰过
        self.assertEqual(dict(self.fx.state.accounts)["ada"], 50)

    def test_structural_failure_is_rejected_on_shadow(self) -> None:
        """账户不存在属于结构错误，由 apply 在影子上抛出，Gate 转成 s3 拒绝。"""
        self.snapshot_counters()
        verdict = self.fx.propose(
            self.fx.ada, "deposit", {"account": "ghost", "amount": 1}
        )
        self.assert_rejected_without_side_effects(verdict, "s3")
        self.assertIn("影子推演", verdict.reason)

    def test_bad_payload_is_rejected_at_schema(self) -> None:
        self.snapshot_counters()
        verdict = self.fx.propose(self.fx.ada, "deposit", {"account": "ada", "amount": -5})
        self.assert_rejected_without_side_effects(verdict, "s0")
        self.assertIn("载荷不合法", verdict.reason)

    def test_accepted_proposal_commits_exactly_one_event(self) -> None:
        before = self.fx.event_count()
        verdict = self.fx.propose(self.fx.ada, "open_account", {"account": "ada"})
        self.assertTrue(verdict.accepted, str(verdict))
        self.assertEqual(self.fx.event_count(), before + 1)
        self.assertEqual(len(verdict.committed), 1)


class GateDeterminismTests(GateTestCase):
    def test_review_is_deterministic(self) -> None:
        """同一 (状态, 提案) 判定 1000 次，结果字段必须逐字相同。

        Gate 是纯函数这件事不能只写在文档里——它决定「策略可被单元测试」是否成立。
        """
        self.fx.propose(self.fx.ada, "open_account", {"account": "ada"})
        state = self.fx.state
        proposal = Proposal("prop_det", "deposit", {"account": "ada", "amount": 7})

        first = self.fx.kernel.gate.review(
            self.fx.ada,
            proposal,
            state=state,
            store=self.fx.store,
            head_seq=self.fx.store.head_seq(),
        )
        baseline = (
            first.verdict.status,
            first.verdict.layer,
            first.verdict.reason,
            tuple((c.seq, c.type, tuple(sorted(c.payload))) for c in first.staged),
        )
        for _ in range(1000):
            again = self.fx.kernel.gate.review(
                self.fx.ada,
                proposal,
                state=state,
                store=self.fx.store,
                head_seq=self.fx.store.head_seq(),
            )
            self.assertEqual(
                (
                    again.verdict.status,
                    again.verdict.layer,
                    again.verdict.reason,
                    tuple((c.seq, c.type, tuple(sorted(c.payload))) for c in again.staged),
                ),
                baseline,
            )


class ProposalRegistryCoverageTests(GateTestCase):
    def test_every_type_is_authorized_and_expandable(self) -> None:
        """注册表里每个类型都必须：有人能提、能展开、产出的事件类型已登记。

        这就是「提案类型策略覆盖率 100%」的可执行版本——
        新增类型时漏配权限或漏配事件，这条会直接红。
        """
        for name, spec in ledger.PROPOSAL_SPECS.items():
            with self.subTest(proposal=name):
                self.assertTrue(spec.produces, f"{name} 没有声明产出事件")
                for event_type in spec.produces:
                    self.assertIn(event_type, ledger.EVENT_TYPES, f"{name} 产出了未登记的事件类型")

                proposers = [p for p, allowed in ledger.AUTHORITY.items() if name in allowed]
                self.assertTrue(proposers, f"{name} 没有任何主体有权提出（死类型）")

                staged = ledger.expand(name, _SAMPLE_PAYLOADS[name], base_seq=0)
                self.assertTrue(staged, f"{name} 展开后没有任何变更")
                self.assertEqual(staged[0].seq, 1)


_SAMPLE_PAYLOADS = {
    "open_account": {"account": "ada"},
    "deposit": {"account": "ada", "amount": 1},
    "withdraw": {"account": "ada", "amount": 1},
    "annotate": {"text": "hi"},
    "attested_deposit": {"account": "ada", "amount": 1, "attested_by": "auditor"},
    "record_memory": {"subject": "ada", "audience": "ada", "summary": "x", "replaces": []},
}


class AdmissionCoverageTests(GateTestCase):
    def test_admitted_events_map_back_to_proposals(self) -> None:
        self.fx.propose(self.fx.ada, "open_account", {"account": "ada"})
        self.fx.propose(self.fx.ada, "deposit", {"account": "ada", "amount": 30})
        self.fx.propose(self.fx.boris, "open_account", {"account": "boris"})

        result = verify_admission_coverage(self.fx.store)
        self.assertEqual(result.status, "pass", str(result))
        self.assertIn("3 条已授权事件", result.detail)
        self.assertIn("系统事件 0 条", result.detail)

    def test_system_events_are_counted_separately(self) -> None:
        self.fx.store.append("account_opened", {"account": "seeded"})
        self.fx.propose(self.fx.ada, "open_account", {"account": "ada"})

        result = verify_admission_coverage(self.fx.store)
        self.assertEqual(result.status, "pass", str(result))
        self.assertIn("系统事件 1 条", result.detail)


if __name__ == "__main__":
    unittest.main()
