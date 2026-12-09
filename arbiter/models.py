"""内核的数据类型。

W2 新增的是**准入相关**的对象：Principal / Proposal / Verdict / Receipt / Ticket / Admission。

一条贯穿全部设计的原则：
**身份来自调用上下文，不来自载荷。** `Principal` 由运行时注入，`Proposal.agent_id`
即使存在也只是用来核对与审计——它绝不能被当成权限判定的依据。
"""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal, Mapping

# 链的起点。写成常量而不是 None，是为了让「第一条事件」也有可校验的 prev。
GENESIS_CHAIN = "sha256:v1:genesis"

VerdictStatus = Literal["accepted", "rejected", "pending"]

# 准入层。S0 是请求级（schema / 重复提案），S1–S3 是闸门，S4b 是回执判定。
VerdictLayer = Literal["s0", "s1", "s2", "s3", "s4a", "s4b", "s5"]


@dataclass(frozen=True, slots=True)
class Principal:
    """调用主体的身份。

    由运行时（kernel 的调用方）注入，**不从 Proposal 里读**。
    这是 S1 能成立的前提：如果身份可以从载荷里声明，那它就等于没有。
    """

    id: str
    roles: tuple[str, ...] = ()

    def __str__(self) -> str:
        return self.id


@dataclass(frozen=True, slots=True)
class Admission:
    """一次写入的授权来源。

    它挂在每一个**由提案产生**的事件上。W4 要验的就是「每笔写入都对应同一主体、
    负载和基线版本的准入结果」——那个「对应」的凭据就是它。
    """

    proposal_id: str
    principal: str
    proposal_type: str
    based_on_version: int
    decided_at_seq: int
    layer: str
    receipt_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposal_id": self.proposal_id,
            "principal": self.principal,
            "proposal_type": self.proposal_type,
            "based_on_version": self.based_on_version,
            "decided_at_seq": self.decided_at_seq,
            "layer": self.layer,
            "receipt_id": self.receipt_id,
        }


@dataclass(frozen=True, slots=True)
class StagedChange:
    """一条**待提交**的业务事件。

    `seq` 由内核在准入时分配，提交时会被校验连续性——
    否则影子推演时用的版本号与真实提交时的可能不一致，
    而 S3 恰恰是在影子上跑的。
    """

    seq: int
    type: str
    payload: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class Event:
    """一条已提交的事实。

    `tick` 是**逻辑时钟**（当前实现直接取 seq），永不取墙钟。
    `actor` 与 `admission` 是 W2 新增的：前者用于感知域，后者是授权凭据。
    """

    seq: int
    event_id: str
    type: str
    actor: str
    payload: Mapping[str, Any]
    tick: int
    payload_sha256: str
    prev_chain: str
    chain: str
    admission: Admission | None = None

    @classmethod
    def build(
        cls,
        *,
        seq: int,
        event_type: str,
        payload: Mapping[str, Any],
        payload_sha256: str,
        prev_chain: str,
        actor: str = "system",
        admission: Admission | None = None,
    ) -> "Event":
        event_id = f"evt_{seq:08d}"
        chain = compute_chain(
            prev_chain=prev_chain,
            event_type=event_type,
            payload_sha256=payload_sha256,
            event_id=event_id,
        )
        return cls(
            seq=seq,
            event_id=event_id,
            type=event_type,
            actor=actor,
            payload=MappingProxyType(dict(payload)),
            tick=seq,
            payload_sha256=payload_sha256,
            prev_chain=prev_chain,
            chain=chain,
            admission=admission,
        )


def compute_chain(*, prev_chain: str, event_type: str, payload_sha256: str, event_id: str) -> str:
    """链哈希：把前一条的链值也吃进来，任何一条被改都会让后续全部对不上。

    注意：W2 **故意没有**把 `actor` / `admission` 纳入链材料。
    理由是它会让 W1 已记录的一万事件指纹失效，而权限维度由另一条检查
    （`verify_admission_coverage`）单独覆盖。代价与理由见 `docs/W2-acceptance.md`。
    """
    from .canonical import sha256_hex

    material = f"{prev_chain}|{event_type}|{payload_sha256}|{event_id}".encode("utf-8")
    return f"sha256:v1:{sha256_hex(material)}"


@dataclass(frozen=True, slots=True)
class Snapshot:
    """一份状态字节快照。**它不是权威**，只是投影（TDD 2.8 / ADR-014）。"""

    seq: int
    blob: str
    blob_sha256: str


@dataclass(frozen=True, slots=True)
class Anchor:
    """日志里的一条 `snapshot_written` 事实，指向某个 seq 的快照。"""

    snapshot_seq: int
    blob_sha256: str
    state_hash: str
    anchor_event_seq: int


@dataclass(frozen=True, slots=True)
class Proposal:
    """一次变更申请。

    `agent_id` 刻意保留但**不参与鉴权**：它只用来与 Principal 核对（不一致就拒并记审计），
    以及在日志里留下「这条提案自报是谁」的痕迹。
    """

    proposal_id: str
    type: str
    payload: Mapping[str, Any]
    evidence: tuple[str, ...] = ()
    based_on_version: int = 0
    narrative: str | None = None
    agent_id: str | None = None


@dataclass(frozen=True, slots=True)
class Receipt:
    """一次副作用（在 W4 里是沙箱执行）的凭据。

    `binds` 是**绑定字段**：它必须与提案中对应字段逐一相等，否则这份回执
    就是在为别的事情作证。W2 用不到真实的测试执行，但绑定校验先立起来——
    因为「回执可以伪造」这个攻击面不等人。
    """

    receipt_id: str
    kind: str
    binds: Mapping[str, Any]
    status: str = "pass"
    # 回执必须绑定它是在哪条基线上跑出来的。没有基线的回执＝可伪造的证据。
    baseline_version: int | None = None
    detail: str = ""
    duration_ms: int = 0

    def __post_init__(self) -> None:
        if self.status not in {"pass", "fail", "timeout", "error"}:
            raise ValueError(f"未知的回执状态：{self.status!r}")


@dataclass(frozen=True, slots=True)
class Ticket:
    """待执行的提案。

    它必须**持久化**：S4a 是异步的（W4 里可能是几十秒的沙箱执行），
    如果只放在内存里，一次重启就会把在途工作静默丢掉。
    """

    ticket_id: str
    proposal_id: str
    principal: str
    proposal_type: str
    payload: Mapping[str, Any]
    based_on_version: int
    receipt_kind: str
    status: str
    created_seq: int

    @property
    def is_pending(self) -> bool:
        return self.status == "pending"


@dataclass(frozen=True, slots=True)
class MemoryEntry:
    """一条记忆。**它是读模型，不是账本状态。**

    事实是「这条摘要基于这些证据、经 Gate 批准写入」——那句话在事件日志里（`memory_written`）。
    这张表只是它的一份可查询投影，随时可以重建；重建不出来才是故障。
    """

    memory_id: str
    subject: str
    audience: str
    summary: str
    evidence: tuple[str, ...]
    replaces: tuple[str, ...]
    seq: int


@dataclass(frozen=True, slots=True)
class Verdict:
    status: VerdictStatus
    layer: str
    reason: str
    proposal_id: str
    committed: tuple[str, ...] = ()
    ticket_id: str | None = None

    @property
    def accepted(self) -> bool:
        return self.status == "accepted"

    @property
    def rejected(self) -> bool:
        return self.status == "rejected"

    @property
    def pending(self) -> bool:
        return self.status == "pending"

    def __str__(self) -> str:
        extra = f" ticket={self.ticket_id}" if self.ticket_id else ""
        return f"[{self.status.upper()}] {self.layer}: {self.reason}{extra}"
