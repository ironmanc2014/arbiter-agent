"""W5 · 记忆是读模型，不是账本。

四条要验的性质，按重要性排：

    1. **关键回归**：别的主体的私有记忆插在两笔可见存款之间，
       「余额构成」仍然能列全——完整性按**任务相关的业务事件**判断，不是整段日志
    2. **摘要不能扩大可见范围**：反馈器把 A 的私事写成给 B 看的摘要，必须被 Gate 拒
    3. **投影可重建**：memory 表从事件日志重建两次，结果一字不差
    4. **压缩有效**：摘要 token 显著少于源事件，且必需证据覆盖率不降
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from arbiter import Kernel, Principal, Proposal, SqliteStore
from arbiter.composer import Composer, PromptTemplate
from arbiter.evidence import EvidenceInsufficient, EvidenceResolved, EvidenceView
from arbiter.reflector import Reflector
from arbiter.tokenizer import default_counter
from packs import ledger

TEMPLATE = PromptTemplate(system="S", tools="T", contract="C")


class MemoryProjectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="arbiter-w5-")
        self.store = SqliteStore(Path(self._tmp.name) / "m.db")
        self.kernel = Kernel(self.store, ledger)
        self.ada = Principal("ada")
        self.boris = Principal("boris")
        self.reflector = Reflector(self.kernel)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _open_and_deposit(self, principal, account, amount) -> str:
        verdict = self.kernel.propose(
            principal, Proposal(f"p_{account}", "open_account", {"account": account})
        )
        assert verdict.accepted, verdict
        verdict = self.kernel.propose(
            principal, Proposal(f"d_{account}_{amount}", "deposit", {"account": account, "amount": amount})
        )
        assert verdict.accepted, verdict
        return verdict.committed[0]

    # ---------------------------------------------------------------- 1
    def test_private_memory_between_deposits_does_not_break_balance_task(self) -> None:
        """关键回归：断档里夹的是一条**无关的私有记忆**，不是账本证据。"""
        self.kernel.propose(self.ada, Proposal("a1", "open_account", {"account": "ada"}))
        self.kernel.propose(self.ada, Proposal("a2", "deposit", {"account": "ada", "amount": 10}))
        self.kernel.propose(self.ada, Proposal("a3", "deposit", {"account": "ada", "amount": 20}))

        # 反馈器给 boris 写一条私有记忆，位置正好落在两笔存款之间。
        # 它本身（`memory_written`）对 ada 不可见，这就是断档的来源。
        reflection = self.reflector.propose_reflection("boris", "boris", [])
        verdict = self.reflector.reflect(reflection)
        self.assertTrue(verdict.accepted, verdict)
        memory_seq = self.store.head().seq

        self.kernel.propose(self.ada, Proposal("a4", "deposit", {"account": "ada", "amount": 30}))

        view = EvidenceView.build(self.store, ledger, self.ada, self.store.head_seq())
        self.assertFalse(view.is_complete(1), "整段日志确实有断档")
        self.assertTrue(
            view.is_complete_for(1, ledger.ACCOUNT_EVENT_TYPES),
            "按任务相关的业务事件看，历史是完整的",
        )

        requirement = ledger.required_evidence(
            ledger.resolve_task("explain_balance", account="ada"), view
        )
        self.assertIsInstance(requirement, EvidenceResolved, requirement)
        self.assertEqual(len(requirement.event_ids), 3)
        self.assertGreater(memory_seq, 0)

    def test_unrelated_business_event_still_blocks(self) -> None:
        """对照：断档里夹的是**别人的账本事件**时，仍然必须报证据不足。"""
        self.kernel.propose(self.ada, Proposal("a1", "open_account", {"account": "ada"}))
        self.kernel.propose(self.boris, Proposal("b1", "open_account", {"account": "boris"}))
        self.kernel.propose(self.ada, Proposal("a2", "deposit", {"account": "ada", "amount": 10}))

        view = EvidenceView.build(self.store, ledger, self.ada, self.store.head_seq())
        requirement = ledger.required_evidence(
            ledger.resolve_task("explain_balance", account="ada"), view
        )
        self.assertIsInstance(requirement, EvidenceInsufficient)

    # ---------------------------------------------------------------- 2
    def test_reflector_cannot_launder_private_events(self) -> None:
        """反馈器读得比别人宽，但它不能把这份宽写进给别人的摘要里。"""
        secret = self.kernel.propose(
            self.ada, Proposal("a1", "open_account", {"account": "ada"})
        ).committed[0]

        reflection = self.reflector.propose_reflection(
            subject="ada", audience="boris", events=[self.store.get_event(secret)]
        )
        verdict = self.reflector.reflect(reflection)

        self.assertTrue(verdict.rejected, verdict)
        self.assertEqual(verdict.layer, "s2")
        self.assertIn("摘要不能扩大可见范围", verdict.reason)
        self.assertEqual(len(self.store.memory_rows()), 0, "被拒的摘要不该落库")

    def test_reflector_may_write_for_the_owner(self) -> None:
        event_id = self._open_and_deposit(self.ada, "ada", 10)
        reflection = self.reflector.propose_reflection(
            subject="ada", audience="ada", events=[self.store.get_event(event_id)]
        )
        verdict = self.reflector.reflect(reflection)
        self.assertTrue(verdict.accepted, verdict)
        self.assertEqual(len(self.store.memory_for("ada")), 1)
        self.assertEqual(self.store.memory_for("boris"), [])

    # ---------------------------------------------------------------- 3
    def test_memory_table_rebuilds_identically(self) -> None:
        event_id = self._open_and_deposit(self.ada, "ada", 10)
        for index in range(3):
            reflection = self.reflector.propose_reflection(
                subject="ada",
                audience="ada",
                events=[self.store.get_event(event_id)],
                summary=f"第 {index} 版摘要",
                replaces=[f"mem_{4 + index:08d}"] if index else [],
            )
            self.reflector.reflect(reflection)

        self.store.rebuild_memory()
        first = self.store.memory_rows()
        self.store.raw_connection().execute("DELETE FROM memory")
        self.store.rebuild_memory()
        second = self.store.memory_rows()

        self.assertEqual(first, second, "两次重建必须一字不差")

    def test_replaces_supersedes_old_memory(self) -> None:
        event_id = self._open_and_deposit(self.ada, "ada", 10)
        first = self.reflector.propose_reflection("ada", "ada", [self.store.get_event(event_id)])
        self.reflector.reflect(first)
        old_id = self.store.memory_for("ada")[0].memory_id

        second = self.reflector.propose_reflection(
            "ada", "ada", [self.store.get_event(event_id)],
            summary="更新后的摘要", replaces=[old_id],
        )
        self.reflector.reflect(second)

        rows = self.store.memory_for("ada")
        self.assertEqual(len(rows), 1)
        self.assertNotEqual(rows[0].memory_id, old_id)

    # ---------------------------------------------------------------- 4
    def test_summary_compresses_and_keeps_evidence(self) -> None:
        self.kernel.propose(self.ada, Proposal("a0", "open_account", {"account": "ada"}))
        events = []
        for index in range(10):
            verdict = self.kernel.propose(
                self.ada,
                Proposal(f"d{index}", "deposit", {"account": "ada", "amount": 10 + index}),
            )
            events.append(self.store.get_event(verdict.committed[0]))

        reflection = self.reflector.propose_reflection("ada", "ada", events)
        counter = default_counter()
        raw_tokens, summary_tokens = reflection.compression(counter, events, ledger.render_event)

        self.assertLess(summary_tokens, raw_tokens / 3, "压缩比不够")
        self.assertEqual(len(reflection.evidence_ids), len(events), "证据覆盖不全")

        verdict = self.reflector.reflect(reflection)
        self.assertTrue(verdict.accepted, verdict)
        stored = self.store.memory_for("ada")[0]
        self.assertEqual(len(stored.evidence), len(events), "落库后证据丢了")


class MemoryInAssemblyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="arbiter-w5a-")
        self.store = SqliteStore(Path(self._tmp.name) / "a.db")
        self.kernel = Kernel(self.store, ledger)
        self.reflector = Reflector(self.kernel)
        self.ada = Principal("ada")

        self.kernel.propose(self.ada, Proposal("a0", "open_account", {"account": "ada"}))
        verdict = self.kernel.propose(
            self.ada, Proposal("a1", "deposit", {"account": "ada", "amount": 10})
        )
        self.deposit_id = verdict.committed[0]
        reflection = self.reflector.propose_reflection(
            "ada", "ada", [self.store.get_event(self.deposit_id)]
        )
        self.reflector.reflect(reflection)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _assemble(self, principal, *, memories=True):
        view = EvidenceView.build(self.store, ledger, principal, self.store.head_seq())
        entries = self.store.memory_for(principal.id) if memories else []
        return Composer(ledger, TEMPLATE, budget=2048, reserve=400).assemble(
            ledger.resolve_task("top_up", account="ada", target=200),
            view,
            self.kernel.state(),
            memories=entries,
        )

    def test_owner_sees_own_memory_in_context(self) -> None:
        assembly = self._assemble(self.ada)
        self.assertEqual(assembly.status, "ok", str(assembly))
        self.assertEqual(len(assembly.memory_ids), 1)
        self.assertIn("记忆[", assembly.prompt_text)

    def test_other_principal_does_not_get_the_memory(self) -> None:
        boris = Principal("boris")
        assembly = self._assemble(boris)
        self.assertEqual(assembly.memory_ids, frozenset())
        self.assertNotIn("记忆[", assembly.prompt_text)


if __name__ == "__main__":
    unittest.main()
