"""M1 运营域的状态、不变量和冻结内核接口。"""

from __future__ import annotations

import json
import random
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from arbiter import Kernel, Principal, Proposal, SqliteStore, checkpoint, replay_from_snapshot
from arbiter.composer import Composer, PromptTemplate
from arbiter.evidence import EvidenceView, ResolvedTask
from arbiter.tokenizer import HeuristicCounter
from ops.pack import OpsPack, compensation_intent_sha


_ACCOUNTS = {"operator_01": "ops", "lead_01": "ops_lead"}
_CHUNK = {"chunk_id": "runbook#1#0-5", "version": "1", "content_sha": "sha256:v1:" + "a" * 64}
_DAY = "2026-12-09"


class OpsPackTests(unittest.TestCase):
    def setUp(self) -> None:
        self.pack = OpsPack(_ACCOUNTS, {"player_001": 500})
        directory = tempfile.TemporaryDirectory(prefix="arbiter-ops-pack-")
        self.addCleanup(directory.cleanup)
        self.store = SqliteStore(Path(directory.name) / "ops.db")
        self.addCleanup(self.store.close)
        self.kernel = Kernel(self.store, self.pack)
        self.operator = Principal("operator_01")

    def compensation(self, identifier: str, amount: int, *, day: str = _DAY) -> dict:
        payload = {
            "compensation_id": identifier,
            "requested_by": self.operator.id,
            "business_day": day,
            "player_id": "player_001",
            "amount": amount,
            "reason": "活动结算遗漏",
            "citations": [dict(_CHUNK)],
        }
        payload["intent_sha"] = compensation_intent_sha(payload)
        return payload

    def apply_compensation(self, state, identifier: str, amount: int):
        (event,) = self.pack.expand(
            "compensation", self.compensation(identifier, amount), state.version
        )
        return self.pack.apply(state, event)

    def test_apply_preserves_existing_nested_daily_grants(self) -> None:
        first = self.apply_compensation(self.pack.GENESIS, "c1", 100)
        serialized = json.dumps(self.pack.to_dict(first), sort_keys=True)
        fingerprint = self.pack.state_hash(first)

        second = self.apply_compensation(first, "c2", 50)

        self.assertEqual(first.daily_grants[_DAY]["player_001"], 100)
        self.assertEqual(second.daily_grants[_DAY]["player_001"], 150)
        self.assertEqual(first.balances["player_001"], 600)
        self.assertEqual(second.balances["player_001"], 650)
        self.assertEqual(json.dumps(self.pack.to_dict(first), sort_keys=True), serialized)
        self.assertEqual(self.pack.state_hash(first), fingerprint)
        self.assertEqual(self.pack.GENESIS.daily_grants, {})
        self.assertEqual(self.pack.GENESIS.balances["player_001"], 500)

    def test_apply_is_deterministic_with_clock_and_randomness_poisoned(self) -> None:
        (event,) = self.pack.expand("compensation", self.compensation("c1", 100), 0)
        boom = AssertionError("领域状态变更不得读取时钟或随机值")
        with (
            patch.object(time, "time", side_effect=boom),
            patch.object(time, "monotonic", side_effect=boom),
            patch.object(random, "random", side_effect=boom),
        ):
            first = self.pack.apply(self.pack.GENESIS, event)
            second = self.pack.apply(self.pack.GENESIS, event)
        self.assertEqual(self.pack.state_hash(first), self.pack.state_hash(second))
        self.assertEqual(first.daily_grants[_DAY]["player_001"], 100)

    def test_serialization_round_trip_preserves_state_hash(self) -> None:
        compensated = self.apply_compensation(self.pack.GENESIS, "c1", 100)
        encoded = json.loads(json.dumps(self.pack.to_dict(compensated)))
        restored = self.pack.from_dict(encoded)
        self.assertEqual(self.pack.to_dict(restored), encoded)
        self.assertEqual(self.pack.state_hash(compensated), self.pack.state_hash(restored))

    def test_reversal_of_an_uncovered_balance_preserves_the_old_state(self) -> None:
        previous = self.apply_compensation(self.pack.GENESIS, "c1", 100)
        raw = self.pack.to_dict(previous)
        raw["balances"]["player_001"] = 25
        low_balance = self.pack.from_dict(raw)
        fingerprint = self.pack.state_hash(low_balance)
        (event,) = self.pack.expand(
            "revert", {"compensation_id": "c1", "reason": "冲正"}, low_balance.version
        )
        with self.assertRaisesRegex(ValueError, "balance_insufficient"):
            self.pack.apply(low_balance, event)
        self.assertEqual(self.pack.state_hash(low_balance), fingerprint)

    def test_checkpoint_anchor_preserves_business_version(self) -> None:
        state = self.kernel.state()
        checkpoint(self.store, self.pack, state)
        restored, seq = replay_from_snapshot(self.store, self.pack)
        self.assertEqual(restored.version, state.version)
        self.assertEqual(self.pack.state_hash(restored), self.pack.state_hash(state))
        self.assertGreater(self.store.head_seq(), seq)

    def test_gate_registration_uses_individual_accounts(self) -> None:
        model = Proposal("p1", "compensation", self.compensation("c1", 100))
        verdict = self.kernel.propose(Principal("ops"), model)
        self.assertEqual((verdict.status, verdict.layer), ("rejected", "s1"))
        self.assertEqual(self.store.event_count(), 0)

    def test_composer_uses_ops_pack_protocol(self) -> None:
        composer = Composer(
            self.pack,
            PromptTemplate("运营请求", "", "返回补偿草稿。"),
            counter=HeuristicCounter(),
        )
        view = EvidenceView.build(self.store, self.pack, self.operator, self.store.head_seq())
        assembly = composer.assemble(
            ResolvedTask("compensation", {"player_id": "player_001"}),
            view,
            self.kernel.state(),
        )
        self.assertTrue(assembly.sendable, assembly.reason)
        self.assertEqual(assembly.principal, self.operator.id)
        self.assertTrue(assembly.rebuild_ok())
