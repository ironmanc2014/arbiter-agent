"""W7 首片的交易、感知域和重放集成回归。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from arbiter import (
    Event,
    Kernel,
    Principal,
    Proposal,
    SqliteStore,
    checkpoint,
    replay_from_snapshot,
    verify_admission_coverage,
    verify_all,
)
from arbiter.composer import Composer, PromptTemplate
from arbiter.evidence import EvidenceView
from arbiter.reasoner import Reasoner
from arbiter.tokenizer import HeuristicCounter
from bench.scripted_model import ScriptedTransport, ok_response
from packs import world

TEMPLATE = PromptTemplate("场景助手", "", "按 JSON 结构提交提案。")


class WorldTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="arbiter-w7-")
        self.addCleanup(temporary.cleanup)
        self.store = SqliteStore(Path(temporary.name) / "world.db")
        self.addCleanup(self.store.close)
        self.kernel = Kernel(self.store, world)
        self.keeper = Principal("keeper")
        self.visitor = Principal("visitor")
        self.archivist = Principal("archivist")
        self.dialogue = self.seed_dialogue("访客询问黄铜钥匙的价格。", ["keeper", "visitor"])
        self.private_dialogue = self.seed_dialogue("档案员记录了未公开的花名册。", ["archivist"])

    def seed_dialogue(self, text: str, audience: list[str]) -> Event:
        return self.store.append("dialogue_turn", {"text": text, "audience": audience})

    def assert_rejected(self, layer: str, principal: Principal, proposal: Proposal) -> None:
        before = (self.store.head_seq(), self.store.event_count(), self.kernel.state())
        verdict = self.kernel.propose(principal, proposal)
        self.assertEqual(verdict.status, "rejected", str(verdict))
        self.assertEqual(verdict.layer, layer, str(verdict))
        self.assertEqual(
            (self.store.head_seq(), self.store.event_count(), self.kernel.state()), before
        )
        audit = self.store.get_proposal(proposal.proposal_id)
        self.assertIsNotNone(audit)
        self.assertEqual((audit["status"], audit["principal"]), ("rejected", principal.id))

    def test_trade_preserves_coins_and_moves_one_key(self) -> None:
        before = self.kernel.state()
        self.assertEqual((before.keeper_gold, before.visitor_gold, before.key_owner), (2, 5, "keeper"))
        verdict = self.kernel.propose(
            self.keeper, Proposal("trade", "offer_trade", {"coins": 3}, (self.dialogue.event_id,))
        )
        self.assertTrue(verdict.accepted, str(verdict))

        after = self.kernel.state()
        self.assertEqual((after.keeper_gold, after.visitor_gold, after.key_owner), (5, 2, "visitor"))
        self.assertEqual(after.keeper_gold + after.visitor_gold, before.keeper_gold + before.visitor_gold)
        trade_event = self.store.head()
        self.assertEqual(trade_event.type, "trade")
        self.assertEqual(trade_event.actor, self.keeper.id)
        self.assertTrue(world.visible(trade_event, self.keeper))
        self.assertTrue(world.visible(trade_event, self.visitor))
        self.assertFalse(world.visible(trade_event, self.archivist))
        self.assertEqual(verify_admission_coverage(self.store).status, "pass")

    def test_authority_comes_from_calling_principal(self) -> None:
        self.assert_rejected(
            "s1", self.visitor, Proposal("wrong_caller", "offer_trade", {"coins": 1}, agent_id="keeper")
        )
        self.assert_rejected(
            "s1", self.keeper, Proposal("wrong_identity", "offer_trade", {"coins": 1}, agent_id="visitor")
        )

    def test_proposal_requires_valid_payload(self) -> None:
        for index, payload in enumerate(({"coins": True}, {"coins": 1, "recipient": "archivist"})):
            with self.subTest(payload=payload):
                self.assert_rejected(
                    "s0", self.keeper, Proposal(f"bad_payload_{index}", "offer_trade", payload)
                )

    def test_proposal_evidence_must_exist_and_be_visible(self) -> None:
        for label, event_id in (("private", self.private_dialogue.event_id), ("missing", "evt_99999999")):
            with self.subTest(label=label):
                self.assert_rejected(
                    "s2", self.keeper, Proposal(label, "offer_trade", {"coins": 1}, (event_id,))
                )

    def test_gate_rejects_trade_beyond_visitor_balance(self) -> None:
        self.assert_rejected(
            "s3", self.keeper, Proposal("too_expensive", "offer_trade", {"coins": 6})
        )

    def test_gate_rejects_second_transfer_of_the_unique_key(self) -> None:
        first = self.kernel.propose(self.keeper, Proposal("first_trade", "offer_trade", {"coins": 1}))
        self.assertTrue(first.accepted, str(first))
        self.assertGreater(self.kernel.state().visitor_gold, 1)
        self.assert_rejected(
            "s3", self.keeper, Proposal("second_trade", "offer_trade", {"coins": 1})
        )

    def test_attitude_shift_enforces_single_and_total_bounds(self) -> None:
        self.assert_rejected(
            "s3", self.keeper, Proposal("single_shift", "shift_attitude", {"delta": 3})
        )
        for index in range(5):
            verdict = self.kernel.propose(
                self.keeper, Proposal(f"good_shift_{index}", "shift_attitude", {"delta": 2})
            )
            self.assertTrue(verdict.accepted, str(verdict))

        self.assertEqual(self.kernel.state().keeper_attitude, 10)
        self.assert_rejected(
            "s3", self.keeper, Proposal("total_shift", "shift_attitude", {"delta": 1})
        )
        shift = self.store.head()
        self.assertTrue(world.visible(shift, self.keeper))
        self.assertFalse(world.visible(shift, self.visitor))

    def test_composer_delivers_only_visible_dialogue(self) -> None:
        composer = Composer(world, TEMPLATE, counter=HeuristicCounter())
        task = world.resolve_task("review_trade", event_id=self.dialogue.event_id)
        head = self.store.head_seq()

        for principal in (self.keeper, self.visitor):
            with self.subTest(principal=principal.id):
                view = EvidenceView.build(self.store, world, principal, head)
                prompt = composer.assemble(task, view, self.kernel.state())
                self.assertTrue(prompt.sendable, prompt.reason)
                self.assertEqual(prompt.required_ids, frozenset({self.dialogue.event_id}))
                self.assertIn(self.dialogue.payload["text"], prompt.prompt_text)
                self.assertNotIn(self.private_dialogue.event_id, prompt.evidence_ids)
                self.assertNotIn(self.private_dialogue.payload["text"], prompt.prompt_text)

        view = EvidenceView.build(self.store, world, self.archivist, head)
        prompt = composer.assemble(task, view, self.kernel.state())
        self.assertEqual(prompt.status, "insufficient_evidence")
        self.assertEqual(prompt.prompt_text, "")

    def test_visible_trade_dialogue_flows_from_composer_to_admission(self) -> None:
        evidence_id = self.dialogue.event_id
        task = world.resolve_task("review_trade", event_id=evidence_id)
        head = self.store.head_seq()
        before = self.kernel.state()
        view = EvidenceView.build(self.store, world, self.keeper, head)
        assembly = Composer(world, TEMPLATE, counter=HeuristicCounter()).assemble(task, view, before)
        transport = ScriptedTransport([ok_response("offer_trade", {"coins": 2}, [evidence_id])])
        outcome = Reasoner(transport).reason(assembly)

        self.assertTrue(outcome.ok, str(outcome))
        self.assertEqual((outcome.attempts, transport.calls), (1, 1))
        request = transport.requests[0]
        self.assertEqual(request.prompt_sha, assembly.prompt_sha)
        self.assertIn(self.dialogue.payload["text"], request.prompt)
        self.assertEqual(outcome.proposal.evidence, (evidence_id,))
        self.assertEqual(outcome.proposal.based_on_version, head)
        self.assertEqual(self.kernel.state(), before)

        verdict = self.kernel.propose(self.keeper, outcome.proposal)
        self.assertTrue(verdict.accepted, str(verdict))
        after = self.kernel.state()
        self.assertEqual((after.keeper_gold, after.visitor_gold, after.key_owner), (4, 3, "visitor"))

    def test_snapshot_and_genesis_replay_have_equal_final_state(self) -> None:
        snapshot_seq = self.store.head_seq()
        before = self.kernel.state()
        checkpoint(self.store, world, before)
        self.assertEqual(self.kernel.state(), before)
        verdict = self.kernel.propose(self.keeper, Proposal("tail_trade", "offer_trade", {"coins": 2}))
        self.assertTrue(verdict.accepted, str(verdict))

        restored, cursor = replay_from_snapshot(self.store, world)
        independent = self.kernel.independent_state()
        self.assertEqual(cursor, snapshot_seq)
        self.assertEqual(restored, self.kernel.state())
        self.assertEqual(restored, independent)
        self.assertEqual(world.state_hash(restored), world.state_hash(independent))
        self.assertEqual([check.status for check in verify_all(self.store, world)], ["pass"] * 3)
