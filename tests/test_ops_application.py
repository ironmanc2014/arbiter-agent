"""M1 的审批、事件提交、冲正和恢复回归。"""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from arbiter import Principal, SqliteStore, replay_from_genesis
from ops.application import Citation, DeliveryRecord, OpsApplication, OpsError
from ops.pack import OpsPack


_ACCOUNTS = {
    "operator_01": "ops",
    "lead_01": "ops_lead",
    "lead_02": "ops_lead",
}
_SESSION = "session-001"
_CHUNK = Citation("runbook#1#0-5", "1", "sha256:v1:" + "a" * 64)


class OpsApplicationTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(prefix="arbiter-ops-m1-")
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "ops.db"
        self.store = SqliteStore(self.database)
        self.addCleanup(lambda: self.store.close())
        self.pack = OpsPack(_ACCOUNTS, {"player_001": 500, "player_002": 20})
        self.day = "2026-12-09"
        self.application = OpsApplication(self.store, self.pack, business_day=lambda: self.day)
        self.operator = Principal("operator_01")
        self.lead = Principal("lead_01")

    def delivery(self, principal: Principal) -> DeliveryRecord:
        return DeliveryRecord(principal.id, _SESSION, "sha256:v1:" + "b" * 64, {_CHUNK.chunk_id: _CHUNK})

    def model_payload(self, amount: int = 100, *, player: str = "player_001") -> dict:
        return {
            "player_id": player,
            "amount": amount,
            "reason": "活动结算遗漏",
            "citations": [_CHUNK.chunk_id],
        }

    def draft(self, principal: Principal, amount: int = 100, *, player: str = "player_001") -> str:
        return self.application.create_draft(
            principal, _SESSION, self.model_payload(amount, player=player),
            delivery=self.delivery(principal),
        )

    def submit(self, key: str, amount: int = 100, *, player: str = "player_001"):
        return self.application.submit_draft(
            self.operator, self.draft(self.operator, amount, player=player), key
        )

    def approve(self, pending):
        self.assertEqual(pending.status, "pending")
        self.assertIsNotNone(pending.ticket_id)
        return self.application.approve(self.lead, pending.ticket_id, "approve", "确认补偿")

    def test_model_cannot_supply_server_fields(self) -> None:
        for field, value in (
            ("compensation_id", "chosen-id"),
            ("requested_by", self.lead.id),
            ("business_day", self.day),
            ("intent_sha", "sha256:v1:" + "c" * 64),
        ):
            with self.subTest(field=field), self.assertRaises(OpsError):
                self.application.create_draft(
                    self.operator, _SESSION, {**self.model_payload(), field: value},
                    delivery=self.delivery(self.operator),
                )
        connection = self.store.raw_connection()
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM ops_drafts").fetchone()[0], 0)
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM tickets").fetchone()[0], 0)
        self.assertEqual(self.store.event_count(), 0)
        self.assertEqual(self.application.kernel.state().balances["player_001"], 500)

    def test_citations_belong_to_the_current_principal_and_session(self) -> None:
        delivery = self.delivery(self.operator)
        for mismatch in (
            replace(delivery, principal_id=self.lead.id),
            replace(delivery, session_id="other-session"),
        ):
            with self.assertRaises(OpsError):
                self.application.create_draft(
                    self.operator, _SESSION, self.model_payload(), delivery=mismatch,
                )
        for citations in ([], ["missing-chunk"]):
            with self.subTest(citations=citations), self.assertRaises(OpsError):
                self.application.create_draft(
                    self.operator, _SESSION, {**self.model_payload(), "citations": citations},
                    delivery=delivery,
                )
        self.assertEqual(self.store.event_count(), 0)

    def test_approve_and_revert_are_replayable(self) -> None:
        genesis_hash = self.pack.state_hash(self.application.kernel.state())
        pending = self.submit("grant-100")
        self.assertEqual(pending.status, "pending")
        self.assertEqual(self.store.event_count(), 0)
        self.assertEqual(self.pack.state_hash(self.application.kernel.state()), genesis_hash)

        approved = self.approve(pending)
        self.assertEqual(approved.status, "accepted")
        (compensation,) = self.store.events()
        self.assertEqual(approved.event_ids, (compensation.event_id,))
        self.assertEqual(compensation.actor, self.operator.id)
        self.assertEqual(compensation.type, "compensated")
        self.assertEqual(self.application.kernel.state().balances["player_001"], 600)

        reversed_operation = self.application.revert(
            self.lead, compensation.payload["compensation_id"], "核对后冲正", "undo-100"
        )
        self.assertEqual(reversed_operation.status, "accepted")
        initial, reversed_event = self.store.events()
        self.assertEqual(initial.event_id, compensation.event_id)
        self.assertEqual(reversed_operation.event_ids, (reversed_event.event_id,))
        self.assertEqual((reversed_event.type, reversed_event.actor), ("reverted", self.lead.id))
        state = self.application.kernel.state()
        self.assertEqual(state.balances["player_001"], 500)
        self.assertEqual(state.daily_grants[self.day]["player_001"], 100)
        self.assertNotEqual(self.pack.state_hash(state), genesis_hash)
        replayed = replay_from_genesis(self.store, self.pack)
        self.assertEqual(self.pack.state_hash(replayed), self.pack.state_hash(state))

    def test_supervisor_cannot_approve_their_own_pending_request(self) -> None:
        pending = self.application.submit_draft(
            self.lead, self.draft(self.lead), "supervisor-draft"
        )
        self.assertEqual(pending.status, "pending")
        with self.assertRaises(OpsError):
            self.application.approve(self.lead, pending.ticket_id, "approve")
        self.assertEqual(self.store.event_count(), 0)

        approved = self.application.approve(Principal("lead_02"), pending.ticket_id, "approve")
        self.assertEqual(approved.status, "accepted")
        self.assertEqual(self.store.events()[0].actor, self.lead.id)

    def test_repeat_submission_and_approval_do_not_duplicate_events(self) -> None:
        identifier = self.draft(self.operator)
        pending = self.application.submit_draft(self.operator, identifier, "grant-once")
        repeated = self.application.submit_draft(self.operator, identifier, "grant-once")
        self.assertEqual((repeated.operation_id, repeated.ticket_id, repeated.status),
                         (pending.operation_id, pending.ticket_id, "pending"))

        approved = self.approve(pending)
        approved_again = self.application.approve(self.lead, pending.ticket_id, "approve")
        self.assertEqual(approved_again.event_ids, approved.event_ids)
        self.assertEqual(approved_again.status, "accepted")
        self.assertEqual(self.store.event_count(), 1)

    def test_idempotency_key_cannot_be_reused_for_different_intent(self) -> None:
        self.submit("same-key", 100)
        with self.assertRaises(OpsError):
            self.submit("same-key", 200)
        self.assertEqual(self.store.event_count(), 0)

    def test_daily_quota_uses_approved_gross_amount(self) -> None:
        self.assertEqual(self.approve(self.submit("grant-max-a", 1000)).status, "accepted")
        first_grant = self.store.events()[0]
        self.assertEqual(self.approve(self.submit("grant-max-b", 1000)).status, "accepted")
        reversed_operation = self.application.revert(
            self.lead, first_grant.payload["compensation_id"], "冲正第一笔", "revert-max-a"
        )
        self.assertEqual(reversed_operation.status, "accepted")
        before_rejection = self.application.kernel.state()
        fingerprint = self.pack.state_hash(before_rejection)
        self.assertEqual(self.submit("over-limit", 1).status, "rejected")
        self.assertEqual(self.store.event_count(), 3)
        self.assertEqual(before_rejection.daily_grants[self.day]["player_001"], 2000)
        self.assertEqual(self.pack.state_hash(before_rejection), fingerprint)
        self.assertEqual(self.pack.state_hash(self.application.kernel.state()), fingerprint)
        self.assertEqual(self.pack.GENESIS.daily_grants, {})

        self.day = "2026-12-10"
        self.assertEqual(self.approve(self.submit("new-day", 1)).status, "accepted")
        self.assertEqual(self.application.kernel.state().daily_grants[self.day]["player_001"], 1)

    def test_approval_after_business_day_is_terminal_without_commit(self) -> None:
        pending = self.submit("before-midnight")
        self.day = "2026-12-10"
        self.assertEqual(self.approve(pending).status, "expired")
        self.assertEqual(self.store.event_count(), 0)
        self.assertFalse(self.store.get_ticket(pending.ticket_id).is_pending)

    def test_another_players_commit_makes_pending_ticket_stale(self) -> None:
        pending = self.submit("old")
        other = self.submit("other", player="player_002")
        self.assertEqual(self.approve(other).status, "accepted")

        self.assertEqual(self.approve(pending).status, "stale")
        (event,) = self.store.events()
        self.assertEqual(event.payload["player_id"], "player_002")

    def test_deny_keeps_business_state_and_resolves_ticket(self) -> None:
        pending = self.submit("grant-will-be-denied")
        denied = self.application.approve(self.lead, pending.ticket_id, "deny", "缺少业务依据")
        self.assertEqual(denied.status, "denied")
        self.assertEqual(denied.event_ids, ())
        self.assertEqual(self.store.event_count(), 0)
        self.assertFalse(self.store.get_ticket(pending.ticket_id).is_pending)

    def test_reversal_is_authorized_and_can_only_happen_once(self) -> None:
        approved = self.approve(self.submit("grant"))
        with self.assertRaises(OpsError) as denied:
            self.application.revert(self.operator, approved.operation_id, "冲正", "without-role")
        self.assertEqual(denied.exception.code, "forbidden")
        self.assertEqual(self.store.event_count(), 1)

        self.assertEqual(
            self.application.revert(self.lead, approved.operation_id, "冲正", "undo").status,
            "accepted",
        )
        before_repeat = self.pack.state_hash(self.application.kernel.state())
        repeated = self.application.revert(self.lead, approved.operation_id, "冲正", "undo-again")
        self.assertEqual(repeated.status, "rejected")
        self.assertIn("already_reverted", repeated.reason)
        self.assertEqual(self.store.event_count(), 2)
        self.assertEqual(self.pack.state_hash(self.application.kernel.state()), before_repeat)

    def test_ledger_reopen_requires_the_same_initial_state(self) -> None:
        self.approve(self.submit("grant"))
        other_initial_state = OpsPack(_ACCOUNTS, {"player_001": 800, "player_002": 20})
        self.store.close()
        self.store = SqliteStore(self.database)
        with self.assertRaises(OpsError) as denied:
            OpsApplication(self.store, other_initial_state, business_day=lambda: self.day)
        self.assertEqual(denied.exception.code, "genesis_mismatch")
        self.assertEqual(self.store.event_count(), 1)

    def test_missing_ticket_after_proposal_audit_has_a_stable_outcome(self) -> None:
        draft = self.draft(self.operator)
        with (
            patch.object(self.store, "create_ticket", side_effect=RuntimeError("interrupted")),
            self.assertRaisesRegex(RuntimeError, "interrupted"),
        ):
            self.application.submit_draft(self.operator, draft, "before-ticket")

        self.store.close()
        self.store = SqliteStore(self.database)
        self.application = OpsApplication(self.store, self.pack, business_day=lambda: self.day)
        (recovered,) = self.application.recover()
        self.assertEqual(recovered.status, "setup_interrupted")
        self.assertEqual(self.application.submit_draft(self.operator, draft, "before-ticket"), recovered)
        self.assertEqual(self.store.event_count(), 0)
        self.assertEqual(self.application.submit_draft(self.operator, draft, "fresh-key").status, "pending")

    def test_recovers_event_committed_before_ticket_update(self) -> None:
        pending = self.submit("grant-before-crash")

        class SimulatedCrash(BaseException):
            pass

        with (
            patch.object(self.store, "resolve_ticket", side_effect=SimulatedCrash),
            self.assertRaises(SimulatedCrash),
        ):
            self.approve(pending)
        (committed,) = self.store.events()
        self.store.close()
        self.store = SqliteStore(self.database)
        self.application = OpsApplication(self.store, self.pack, business_day=lambda: self.day)

        self.application.recover()
        approved = self.application.approve(self.lead, pending.ticket_id, "approve")
        self.assertEqual(approved.status, "accepted")
        self.assertEqual(approved.event_ids, (committed.event_id,))
        self.assertEqual(self.store.event_count(), 1)
        self.assertFalse(self.store.get_ticket(pending.ticket_id).is_pending)
