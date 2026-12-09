"""单账本运营应用。草稿、审批审计与事件使用同一份 SQLite 数据库。"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping
from uuid import uuid4

from arbiter import Kernel, Principal, Proposal, SqliteStore
from arbiter.canonical import canon_text
from arbiter.models import Event, Ticket, Verdict

from .citation import Citation as Citation
from .citation import DeliveryRecord as DeliveryRecord
from .citation import OpsError as OpsError
from .citation import validate_citations
from .confirm import ApprovalExecutor
from .pack import OpsPack, compensation_intent_sha

_MODEL_FIELDS = frozenset({"player_id", "amount", "reason", "citations"})
_SERVER_FIELDS = frozenset({"compensation_id", "requested_by", "business_day", "intent_sha"})
_OPEN_STATES = ("intent", "pending")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS ops_ledger (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    genesis_hash TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ops_drafts (
    draft_id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    session_id TEXT NOT NULL,
    prompt_sha TEXT NOT NULL,
    payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ops_operations (
    operation_id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    kind TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    start_seq INTEGER NOT NULL,
    status TEXT NOT NULL,
    ticket_id TEXT UNIQUE,
    event_ids_json TEXT NOT NULL DEFAULT '[]',
    reason TEXT NOT NULL DEFAULT '',
    UNIQUE (owner, kind, idempotency_key)
);

CREATE TABLE IF NOT EXISTS ops_approvals (
    ticket_id TEXT PRIMARY KEY,
    approver_id TEXT NOT NULL,
    decision TEXT NOT NULL,
    reason TEXT NOT NULL,
    decided_at TEXT NOT NULL,
    intent_sha TEXT NOT NULL,
    receipt_id TEXT NOT NULL UNIQUE
);
"""


@dataclass(frozen=True, slots=True)
class Operation:
    operation_id: str
    status: str
    ticket_id: str | None
    event_ids: tuple[str, ...]
    reason: str = ""


def _required_text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise OpsError("invalid_payload", f"{field} 必须是非空字符串")
    return value.strip()


def _business_day() -> str:
    return datetime.now(timezone(timedelta(hours=8))).date().isoformat()


class OpsApplication:
    """由 SQLite 连接的所属线程串行调用。"""

    def __init__(
        self,
        store: SqliteStore,
        pack: OpsPack,
        *,
        business_day: Callable[[], str] = _business_day,
    ) -> None:
        self.store = store
        self.pack = pack
        self.kernel = Kernel(store, pack, projections=[])
        self.business_day = business_day
        self._conn = store.raw_connection()
        self._conn.executescript(_SCHEMA)
        genesis_hash = pack.state_hash(pack.GENESIS)
        self._conn.execute(
            "INSERT OR IGNORE INTO ops_ledger VALUES (1, ?)", (genesis_hash,)
        )
        stored = self._conn.execute("SELECT genesis_hash FROM ops_ledger WHERE singleton = 1").fetchone()
        if stored["genesis_hash"] != genesis_hash:
            raise OpsError("genesis_mismatch", "启动配置与账本的初始状态指纹不一致")

    def _require_authority(self, principal: Principal, kind: str) -> None:
        if kind not in self.pack.AUTHORITY.get(principal.id, ()):
            raise OpsError("forbidden", "当前账号无权提交该操作")

    def query_player(self, principal: Principal, player_id: str) -> dict[str, str | int]:
        self._require_authority(principal, "compensation")
        player = _required_text(player_id, "player_id")
        state = self.kernel.state()
        if player not in state.balances:
            raise OpsError("unknown_player", "玩家不存在")
        return {
            "player_id": player,
            "balance": state.balances[player],
            "daily_granted": state.daily_grants.get(self.business_day(), {}).get(player, 0),
        }

    def create_draft(
        self,
        principal: Principal,
        session_id: str,
        payload: Mapping[str, Any],
        *,
        delivery: DeliveryRecord,
    ) -> str:
        self._require_authority(principal, "compensation")
        if not isinstance(payload, Mapping):
            raise OpsError("invalid_payload", "模型草稿必须是对象")
        protected = _SERVER_FIELDS & payload.keys()
        if protected:
            raise OpsError("reserved_fields", f"模型草稿填写了服务字段：{', '.join(sorted(protected))}")
        if payload.keys() != _MODEL_FIELDS:
            raise OpsError("invalid_payload", "模型草稿字段必须为 player_id、amount、reason、citations")
        citations = validate_citations(principal, session_id, payload["citations"], delivery)

        amount = payload["amount"]
        if type(amount) is not int or not 1 <= amount <= 1000:
            raise OpsError("invalid_payload", "补偿金额必须是 1～1000 的整数")
        draft = {
            "player_id": _required_text(payload["player_id"], "player_id"),
            "amount": amount,
            "reason": _required_text(payload["reason"], "reason"),
            "citations": citations,
        }
        draft_id = f"draft_{uuid4().hex}"
        self._conn.execute(
            "INSERT INTO ops_drafts VALUES (?, ?, ?, ?, ?)",
            (draft_id, principal.id, session_id, delivery.prompt_sha, canon_text(draft)),
        )
        return draft_id

    def submit_draft(self, principal: Principal, draft_id: str, idempotency_key: str) -> Operation:
        self._require_authority(principal, "compensation")
        draft = self._conn.execute(
            "SELECT payload_json FROM ops_drafts WHERE draft_id = ? AND owner = ?",
            (draft_id, principal.id),
        ).fetchone()
        if draft is None:
            raise OpsError("draft_not_found", "当前账号的补偿草稿不存在")
        key = _required_text(idempotency_key, "idempotency_key")
        existing = self._find_operation(principal.id, "compensation", key)
        operation_id = existing["operation_id"] if existing else f"ops_{uuid4().hex}"
        day = json.loads(existing["payload_json"])["business_day"] if existing else self.business_day()
        payload = {
            **json.loads(draft["payload_json"]),
            "compensation_id": operation_id,
            "requested_by": principal.id,
            "business_day": day,
        }
        payload["intent_sha"] = compensation_intent_sha(payload)
        return self._start(principal, "compensation", key, operation_id, payload, existing)

    def revert(
        self, principal: Principal, compensation_id: str, reason: str, idempotency_key: str
    ) -> Operation:
        self._require_authority(principal, "revert")
        key = _required_text(idempotency_key, "idempotency_key")
        existing = self._find_operation(principal.id, "revert", key)
        payload = {
            "compensation_id": _required_text(compensation_id, "compensation_id"),
            "reason": _required_text(reason, "reason"),
        }
        operation_id = existing["operation_id"] if existing else f"ops_{uuid4().hex}"
        return self._start(principal, "revert", key, operation_id, payload, existing)

    def approve(self, principal: Principal, ticket_id: str, decision: str, reason: str = "") -> Operation:
        self._require_authority(principal, "revert")
        if decision not in ("approve", "deny") or not isinstance(reason, str):
            raise OpsError("invalid_payload", "审批决定必须是 approve 或 deny，且说明为字符串")
        row = self._conn.execute(
            "SELECT * FROM ops_operations WHERE ticket_id = ?", (ticket_id,)
        ).fetchone()
        if row is None:
            raise OpsError("ticket_not_found", "运营审批票据不存在")
        if principal.id == row["owner"]:
            raise OpsError("self_approval", "发起人不能审批自己的补偿")

        current = self._advance(row)
        if current.status != "pending":
            return current
        payload = json.loads(row["payload_json"])
        self._conn.execute(
            "INSERT INTO ops_approvals VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                ticket_id, principal.id, decision, reason, datetime.now(timezone.utc).isoformat(),
                payload["intent_sha"], f"approval_{row['operation_id']}",
            ),
        )
        return self._advance(self._operation(row["operation_id"]))

    def recover(self) -> tuple[Operation, ...]:
        rows = self._conn.execute(
            "SELECT * FROM ops_operations WHERE status IN (?, ?) ORDER BY rowid", _OPEN_STATES
        ).fetchall()
        return tuple(self._advance(row) for row in rows)

    def approval_record(self, ticket_id: str) -> dict[str, str] | None:
        """Read the human decision actually recorded for this ticket."""
        row = self._conn.execute(
            "SELECT approver_id AS approver, decision, reason FROM ops_approvals WHERE ticket_id = ?",
            (ticket_id,),
        ).fetchone()
        return dict(row) if row else None

    def _find_operation(self, owner: str, kind: str, key: str) -> sqlite3.Row | None:
        return self._conn.execute(
            "SELECT * FROM ops_operations WHERE owner = ? AND kind = ? AND idempotency_key = ?",
            (owner, kind, key),
        ).fetchone()

    def _start(
        self, principal: Principal, kind: str, key: str, operation_id: str,
        payload: dict[str, Any], existing: sqlite3.Row | None,
    ) -> Operation:
        encoded = canon_text(payload)
        if existing is not None:
            if existing["payload_json"] != encoded:
                raise OpsError("idempotency_conflict", "同一幂等键对应不同业务意图")
            return self._advance(existing)
        self._conn.execute(
            "INSERT INTO ops_operations (operation_id, owner, kind, idempotency_key, payload_json,"
            " start_seq, status) VALUES (?, ?, ?, ?, ?, ?, 'intent')",
            (operation_id, principal.id, kind, key, encoded, self.store.head_seq()),
        )
        return self._advance(self._operation(operation_id))

    def _operation(self, operation_id: str) -> sqlite3.Row:
        row = self._conn.execute(
            "SELECT * FROM ops_operations WHERE operation_id = ?", (operation_id,)
        ).fetchone()
        assert row is not None
        return row

    def _save(
        self, row: sqlite3.Row, status: str, *, reason: str = "",
        ticket_id: str | None = None, event_ids: tuple[str, ...] = (),
    ) -> Operation:
        ticket_id = ticket_id or row["ticket_id"]
        self._conn.execute(
            "UPDATE ops_operations SET status = ?, ticket_id = ?, event_ids_json = ?, reason = ?"
            " WHERE operation_id = ?",
            (status, ticket_id, canon_text(list(event_ids)), reason, row["operation_id"]),
        )
        return Operation(row["operation_id"], status, ticket_id, event_ids, reason)

    def _advance(self, row: sqlite3.Row) -> Operation:
        if row["status"] not in _OPEN_STATES:
            return Operation(
                row["operation_id"], row["status"], row["ticket_id"],
                tuple(json.loads(row["event_ids_json"])), row["reason"],
            )

        proposal_id = row["operation_id"]
        payload = json.loads(row["payload_json"])
        core = self.store.get_proposal(proposal_id)
        ticket_id = f"tkt_{proposal_id}"
        ticket = self.store.get_ticket(ticket_id) if row["kind"] == "compensation" else None
        approval = self._conn.execute(
            "SELECT * FROM ops_approvals WHERE ticket_id = ?", (ticket_id,)
        ).fetchone()
        events = [
            event for event in self.store.iter_events(since_seq=row["start_seq"])
            if event.admission is not None and event.admission.proposal_id == proposal_id
        ]
        if core is not None and (
            (core["principal"], core["proposal_type"], core["payload_json"])
            != (row["owner"], row["kind"], row["payload_json"])
        ):
            return self._save(row, "reconciliation_required", reason="提案审计与操作记录不一致")

        if ticket is not None and (
            ticket.proposal_id != proposal_id or ticket.principal != row["owner"]
            or ticket.proposal_type != row["kind"] or ticket.receipt_kind != "approval"
            or canon_text(dict(ticket.payload)) != row["payload_json"]
        ):
            return self._save(row, "reconciliation_required", reason="票据与操作记录不一致")

        if events:
            return self._settle_committed(row, events, core, ticket, approval)
        if core is None:
            if ticket is not None or row["status"] != "intent":
                return self._save(row, "reconciliation_required", reason="缺少内核提案记录")
            if row["kind"] == "compensation" and payload["business_day"] != self.business_day():
                return self._save(row, "expired", reason="补偿业务日已过期")
            verdict = self.kernel.propose(
                Principal(row["owner"]), Proposal(proposal_id, row["kind"], payload)
            )
            return self._save_verdict(row, verdict)

        if ticket is None:
            if core["status"] == "rejected":
                return self._save(row, "rejected", reason=core["reason"])
            status = "setup_interrupted" if core["status"] == "pending" else "reconciliation_required"
            return self._save(row, status, reason="提案记录与业务事件或票据不完整")
        return self._advance_approval(row, ticket, approval, payload, core)

    def _advance_approval(
        self, row: sqlite3.Row, ticket: Ticket, approval: sqlite3.Row | None,
        payload: dict[str, Any], core: dict[str, Any],
    ) -> Operation:
        if core["status"] == "accepted" or ticket.status == "completed":
            return self._save(row, "reconciliation_required", reason="批准记录缺少已提交事件")
        if approval is not None and approval["decision"] == "deny":
            return self._end_ticket(row, ticket, "denied", approval["reason"])
        if payload["business_day"] != self.business_day() or ticket.status == "expired":
            return self._end_ticket(row, ticket, "expired", "补偿业务日已过期")
        if self.kernel.version != ticket.based_on_version or ticket.status == "stale":
            return self._end_ticket(row, ticket, "stale", "票据基线已陈旧")
        if ticket.status == "rejected":
            return self._end_ticket(row, ticket, "rejected", core["reason"] or "审批已被拒绝")
        if not ticket.is_pending or core["status"] != "pending":
            return self._save(row, "reconciliation_required", reason="票据和提案处于意外状态")
        if approval is None:
            return self._save(row, "pending", ticket_id=ticket.ticket_id, reason=core["reason"])

        if (
            approval["decision"] != "approve"
            or approval["intent_sha"] != payload["intent_sha"]
            or approval["approver_id"] == row["owner"]
            or "revert" not in self.pack.AUTHORITY.get(approval["approver_id"], ())
            or "compensation" not in self.pack.AUTHORITY.get(row["owner"], ())
        ):
            return self._end_ticket(row, ticket, "rejected", "已记录的审批不再满足授权条件")

        executor = ApprovalExecutor(
            ticket_id=ticket.ticket_id, receipt_id=approval["receipt_id"],
            requester_id=row["owner"], intent_sha=approval["intent_sha"],
        )
        verdict = self.kernel.run_ticket(ticket.ticket_id, executor)
        if verdict.rejected:
            return self._end_ticket(row, ticket, "rejected", verdict.reason)
        return self._save_verdict(row, verdict)

    def _end_ticket(self, row: sqlite3.Row, ticket: Ticket, status: str, reason: str) -> Operation:
        self.store.resolve_ticket(ticket.ticket_id, status, self.store.head_seq(), None)
        self.store.resolve_proposal(ticket.proposal_id, "rejected", "s4a", reason)
        return self._save(row, status, reason=reason, ticket_id=ticket.ticket_id)

    def _settle_committed(
        self, row: sqlite3.Row, events: list[Event], core: dict[str, Any] | None,
        ticket: Ticket | None, approval: sqlite3.Row | None,
    ) -> Operation:
        payload = json.loads(row["payload_json"])
        staged = self.pack.expand(row["kind"], payload, events[0].seq - 1)
        expected = [(change.seq, change.type, canon_text(dict(change.payload))) for change in staged]
        actual = [(event.seq, event.type, canon_text(dict(event.payload))) for event in events]
        if expected != actual or any(
            event.actor != row["owner"] or event.admission is None
            or event.admission.principal != row["owner"]
            or event.admission.proposal_type != row["kind"] for event in events
        ):
            return self._save(row, "reconciliation_required", reason="已提交事件与操作意图不一致")

        admission = events[0].admission
        assert admission is not None
        if row["kind"] == "compensation":
            if (
                core is None or ticket is None or approval is None or approval["decision"] != "approve"
                or approval["intent_sha"] != payload["intent_sha"]
                or approval["receipt_id"] != admission.receipt_id
                or approval["approver_id"] == row["owner"]
                or ticket.based_on_version != admission.based_on_version
                or core["status"] not in ("pending", "accepted")
                or ticket.status not in ("pending", "completed")
            ):
                return self._save(row, "reconciliation_required", reason="已提交补偿缺少匹配的审批记录")
            self.store.resolve_ticket(ticket.ticket_id, "completed", events[-1].seq, admission.receipt_id)
            self.store.resolve_proposal(row["operation_id"], "accepted", admission.layer, "已核对提交事件")
        elif core is None:
            self.store.record_proposal(
                proposal=Proposal(row["operation_id"], row["kind"], payload),
                principal_id=row["owner"], status="accepted", layer=admission.layer, reason="已核对提交事件",
            )
        elif core["status"] != "accepted":
            return self._save(row, "reconciliation_required", reason="已提交冲正的提案审计状态不一致")
        return self._save(
            row, "accepted", ticket_id=ticket.ticket_id if ticket is not None else None,
            event_ids=tuple(event.event_id for event in events),
        )

    def _save_verdict(self, row: sqlite3.Row, verdict: Verdict) -> Operation:
        return self._save(
            row, verdict.status, reason=verdict.reason,
            ticket_id=verdict.ticket_id, event_ids=verdict.committed,
        )

