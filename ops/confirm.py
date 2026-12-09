"""补偿审批决定与内核回执之间的适配。"""

from __future__ import annotations

from dataclasses import dataclass

from arbiter.models import Receipt, Ticket


@dataclass(frozen=True, slots=True, kw_only=True)
class ApprovalExecutor:
    """把应用层已确认的审批决定绑定到原票据。"""

    ticket_id: str
    receipt_id: str
    requester_id: str
    intent_sha: str

    def run(self, ticket: Ticket, *, bind_fields: tuple[str, ...]) -> Receipt:
        binds = {"requested_by": self.requester_id, "intent_sha": self.intent_sha}
        if bind_fields != tuple(binds):
            raise ValueError("补偿审批的回执绑定字段不符")
        if not all(
            isinstance(value, str) and value.strip()
            for value in (self.ticket_id, self.receipt_id, *binds.values())
        ):
            raise ValueError("票据、回执、发起人和意图指纹必须有值")
        if ticket.ticket_id != self.ticket_id or ticket.principal != self.requester_id:
            raise ValueError("审批决定与票据或发起人不符")
        if ticket.proposal_type != "compensation" or ticket.receipt_kind != "approval":
            raise ValueError("票据类型与补偿审批不符")
        if any(ticket.payload.get(field) != value for field, value in binds.items()):
            raise ValueError("审批决定与票据载荷不符")

        return Receipt(
            receipt_id=self.receipt_id,
            kind=ticket.receipt_kind,
            binds=binds,
            status="pass",
            baseline_version=ticket.based_on_version,
        )
