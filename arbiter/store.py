"""事件日志 + 快照 + 准入记录（W2）。

这一层只做四件事，别的一概不做：
    1. 追加事实（单写者串行化，链哈希连续）
    2. **按准入凭据提交**一批业务事件（原子：要么全部写入，要么全不写）
    3. 存快照字节（投影，不是权威）+ 把指纹记成一条事实（锚点）
    4. 留档提案与被拒记录（TDD 2.3：只存成功的日志只能审计，存拒绝的才能做安全分析）

**两条写入路径，枚举即封闭**（TDD I1）：
    `append`  —— 引导/系统路径（W1 的灌数据、压测、锚点事实）
    `commit`  —— 受准入约束的业务路径，必须带 `Admission`
第三条要加，得先写 ADR。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence

from .canonical import canon_text, payload_hash
from .models import (
    Admission,
    Anchor,
    Event,
    GENESIS_CHAIN,
    Proposal,
    Snapshot,
    StagedChange,
    Ticket,
)

SCHEMA_VERSION = 3

# 事实类型白名单：不是「业务事件」，是内核自身产生的观测记录。
FACT_TYPES = frozenset({"snapshot_written"})

_SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=FULL;

CREATE TABLE IF NOT EXISTS events (
    seq            INTEGER PRIMARY KEY,
    event_id       TEXT NOT NULL UNIQUE,
    type           TEXT NOT NULL,
    actor          TEXT NOT NULL,
    payload_json   TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    tick           INTEGER NOT NULL,
    prev_chain     TEXT NOT NULL,
    chain          TEXT NOT NULL,
    admission_json TEXT
);

CREATE TABLE IF NOT EXISTS snapshots (
    seq          INTEGER PRIMARY KEY,
    blob         TEXT NOT NULL,
    blob_sha256  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS proposals (
    proposal_id   TEXT PRIMARY KEY,
    principal     TEXT NOT NULL,
    proposal_type TEXT NOT NULL,
    payload_json  TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    status        TEXT NOT NULL,
    layer         TEXT NOT NULL,
    reason        TEXT NOT NULL,
    created_seq   INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS memory (
    memory_id     TEXT PRIMARY KEY,
    subject       TEXT NOT NULL,
    audience      TEXT NOT NULL,
    summary       TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    replaces_json TEXT NOT NULL,
    seq           INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS tickets (
    ticket_id         TEXT PRIMARY KEY,
    proposal_id       TEXT NOT NULL,
    principal         TEXT NOT NULL,
    proposal_type     TEXT NOT NULL,
    payload_json      TEXT NOT NULL,
    based_on_version  INTEGER NOT NULL,
    receipt_kind      TEXT NOT NULL,
    status            TEXT NOT NULL,
    created_seq       INTEGER NOT NULL,
    resolved_seq      INTEGER,
    receipt_id        TEXT
);
"""


class StoreError(RuntimeError):
    """存储层拒绝了一次操作。"""


class DuplicateProposal(StoreError):
    """同一个 proposal_id 被提交了两次。"""


class SqliteStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._open()

    def _open(self) -> None:
        existing = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
        if existing not in (0, SCHEMA_VERSION):
            raise StoreError(
                f"库结构版本是 {existing}，当前需要 {SCHEMA_VERSION}。"
                "W1 的库请直接重建（本项目尚无迁移承诺，重建比迁移更诚实）。"
            )
        self._conn.executescript(_SCHEMA)
        self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    # ------------------------------------------------------------------ 生命周期
    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "SqliteStore":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------ 读
    def head(self) -> Event | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM events ORDER BY seq DESC LIMIT 1"
            ).fetchone()
        return _row_to_event(row) if row else None

    def head_seq(self) -> int:
        head = self.head()
        return head.seq if head else 0

    def event_count(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])

    def events(self, upto_seq: int | None = None, *, since_seq: int = 0) -> list[Event]:
        return list(self.iter_events(upto_seq, since_seq=since_seq))

    def iter_events(
        self, upto_seq: int | None = None, *, since_seq: int = 0
    ) -> Iterator[Event]:
        """按 seq 升序读取 `(since_seq, upto_seq]` 区间。

        增量重放只需要尾部，所以这条读取必须支持下界——
        否则「只应用新增部分」会退化成「全量读出来再跳过」，白读一遍。
        """
        sql = "SELECT * FROM events WHERE seq > ?"
        args: list[Any] = [since_seq]
        if upto_seq is not None:
            sql += " AND seq <= ?"
            args.append(upto_seq)
        sql += " ORDER BY seq ASC"
        with self._lock:
            rows = self._conn.execute(sql, tuple(args)).fetchall()
        for row in rows:
            yield _row_to_event(row)

    def get_event(self, event_id: str) -> Event | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM events WHERE event_id = ?", (event_id,)
            ).fetchone()
        return _row_to_event(row) if row else None

    def read_snapshot(self, seq: int) -> Snapshot | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT seq, blob, blob_sha256 FROM snapshots WHERE seq = ?", (seq,)
            ).fetchone()
        return _row_to_snapshot(row)

    def latest_snapshot(self, upto_seq: int | None = None) -> Snapshot | None:
        sql = "SELECT seq, blob, blob_sha256 FROM snapshots"
        args: tuple[Any, ...] = ()
        if upto_seq is not None:
            sql += " WHERE seq <= ?"
            args = (upto_seq,)
        sql += " ORDER BY seq DESC LIMIT 1"
        with self._lock:
            row = self._conn.execute(sql, args).fetchone()
        return _row_to_snapshot(row)

    def anchor_for(self, snapshot_seq: int) -> Anchor | None:
        """取指向某个快照的**最新**锚点。

        同一个 seq 可能有多条锚点（快照被重写后又记了一次），以最新的一条为准——
        否则一次错误的重记永远不会生效，反例 B 也就永远构造不出来。

        锚点可能**晚于**它描述的快照（先落盘、后记锚）。若进程在两者之间退出，
        锚点不存在，该快照视为不可信，调用方应回落到全量重放（ADR-004）。
        """
        for anchor in reversed(self._all_anchors()):
            if anchor.snapshot_seq == snapshot_seq:
                return anchor
        return None

    def latest_anchor(self) -> Anchor | None:
        anchors = self._all_anchors()
        return anchors[-1] if anchors else None

    def _all_anchors(self) -> list[Anchor]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT seq, payload_json FROM events "
                "WHERE type = 'snapshot_written' ORDER BY seq ASC"
            ).fetchall()
        out: list[Anchor] = []
        for row in rows:
            payload = json.loads(row["payload_json"])
            out.append(
                Anchor(
                    snapshot_seq=int(payload["seq"]),
                    blob_sha256=str(payload["blob_sha256"]),
                    state_hash=str(payload["state_hash"]),
                    anchor_event_seq=int(row["seq"]),
                )
            )
        return out

    # ------------------------------------------------------------------ 提案与票据
    def get_proposal(self, proposal_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM proposals WHERE proposal_id = ?", (proposal_id,)
            ).fetchone()
        return dict(row) if row else None

    def record_proposal(
        self,
        *,
        proposal: Proposal,
        principal_id: str,
        status: str,
        layer: str,
        reason: str,
    ) -> None:
        """留档，**包括被拒的**。重复的 proposal_id 直接拒绝。"""
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT INTO proposals (proposal_id, principal, proposal_type, payload_json,"
                    " evidence_json, status, layer, reason, created_seq)"
                    " VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        proposal.proposal_id,
                        principal_id,
                        proposal.type,
                        canon_text(dict(proposal.payload)),
                        canon_text(list(proposal.evidence)),
                        status,
                        layer,
                        reason,
                        self.head_seq() + 1,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise DuplicateProposal(f"重复的 proposal_id：{proposal.proposal_id}") from exc

    def resolve_proposal(self, proposal_id: str, status: str, layer: str, reason: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE proposals SET status = ?, layer = ?, reason = ? WHERE proposal_id = ?",
                (status, layer, reason, proposal_id),
            )

    def create_ticket(self, ticket: Ticket) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO tickets (ticket_id, proposal_id, principal, proposal_type,"
                " payload_json, based_on_version, receipt_kind, status, created_seq)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    ticket.ticket_id,
                    ticket.proposal_id,
                    ticket.principal,
                    ticket.proposal_type,
                    canon_text(dict(ticket.payload)),
                    ticket.based_on_version,
                    ticket.receipt_kind,
                    ticket.status,
                    ticket.created_seq,
                ),
            )

    # ------------------------------------------------------------------ 记忆投影
    def rebuild_memory(self) -> int:
        """从 `memory_written` 事件重放整张记忆表。

        投影的规矩（TDD 2.8）：抛掉、重建、结果必须一致。所以这里从不做增量更新，
        每次都从零重来——慢一点，但「重建得出来」本身就是一次自检。
        """
        with self._lock:
            self._conn.execute("DELETE FROM memory")
            rows = self._conn.execute(
                "SELECT seq, payload_json FROM events WHERE type = 'memory_written'"
                " ORDER BY seq ASC"
            ).fetchall()
            count = 0
            for row in rows:
                payload = json.loads(row["payload_json"])
                for replaced in payload.get("replaces", []):
                    self._conn.execute("DELETE FROM memory WHERE memory_id = ?", (replaced,))
                self._conn.execute(
                    "INSERT OR REPLACE INTO memory (memory_id, subject, audience, summary,"
                    " evidence_json, replaces_json, seq) VALUES (?,?,?,?,?,?,?)",
                    (
                        payload["memory_id"],
                        payload["subject"],
                        payload["audience"],
                        payload["summary"],
                        canon_text(list(payload.get("evidence", []))),
                        canon_text(list(payload.get("replaces", []))),
                        int(row["seq"]),
                    ),
                )
                count += 1
            return count

    def memory_for(self, audience: str) -> list[Any]:
        from .models import MemoryEntry

        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM memory WHERE audience = ? ORDER BY seq ASC", (audience,)
            ).fetchall()
        return [
            MemoryEntry(
                memory_id=row["memory_id"],
                subject=row["subject"],
                audience=row["audience"],
                summary=row["summary"],
                evidence=tuple(json.loads(row["evidence_json"])),
                replaces=tuple(json.loads(row["replaces_json"])),
                seq=int(row["seq"]),
            )
            for row in rows
        ]

    def memory_rows(self) -> list[dict[str, Any]]:
        """原样导出，供「两次重建是否一致」的比对使用。"""
        with self._lock:
            rows = self._conn.execute("SELECT * FROM memory ORDER BY memory_id").fetchall()
        return [dict(row) for row in rows]

    def get_ticket(self, ticket_id: str) -> Ticket | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)
            ).fetchone()
        if row is None:
            return None
        return Ticket(
            ticket_id=row["ticket_id"],
            proposal_id=row["proposal_id"],
            principal=row["principal"],
            proposal_type=row["proposal_type"],
            payload=json.loads(row["payload_json"]),
            based_on_version=int(row["based_on_version"]),
            receipt_kind=row["receipt_kind"],
            status=row["status"],
            created_seq=int(row["created_seq"]),
        )

    def resolve_ticket(self, ticket_id: str, status: str, resolved_seq: int, receipt_id: str | None) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE tickets SET status = ?, resolved_seq = ?, receipt_id = ?"
                " WHERE ticket_id = ?",
                (status, resolved_seq, receipt_id, ticket_id),
            )

    # ------------------------------------------------------------------ 写
    def append(self, event_type: str, payload: Mapping[str, Any]) -> Event:
        """**系统路径**：引导、压测、种子数据。

        业务写入必须走 `Kernel.propose()`。名字保留 `append` 是历史原因，
        但它不带准入凭据——所以 `verify_admission_coverage` 会把这类事件
        单独统计为 `system`，而不是算作「已授权」。
        """
        if event_type in FACT_TYPES:
            raise StoreError(
                f"{event_type!r} 是事实类型，请走 record_fact()，不要在业务流里混入"
            )
        with self._lock:
            seq = self.head_seq() + 1
        return self._insert_batch(
            [(None, event_type, payload)], actor="system", admission=None
        )[0]

    def record_fact(self, event_type: str, payload: Mapping[str, Any]) -> Event:
        """追加一条内核事实（目前只有快照锚点）。受白名单约束。"""
        if event_type not in FACT_TYPES:
            raise StoreError(
                f"{event_type!r} 不在事实白名单内：{sorted(FACT_TYPES)}。"
                "新增事实类型属于改架构，需要 ADR。"
            )
        with self._lock:
            seq = self.head_seq() + 1
        return self._insert_batch(
            [(None, event_type, payload)], actor="system", admission=None
        )[0]

    def commit(self, admission: Admission, staged: Sequence[StagedChange]) -> tuple[Event, ...]:
        """按准入凭据提交一批事件。**一个事务：要么全写，要么全不写。**"""
        if admission is None:
            raise StoreError("commit() 必须带准入凭据；无授权写入请走 append()")
        if not staged:
            raise StoreError("没有可提交的变更")
        with self._lock:
            expected = self.head_seq() + 1
            for offset, change in enumerate(staged):
                if change.seq != expected + offset:
                    raise StoreError(
                        f"待提交事件的 seq 不连续：期望 {expected + offset}，"
                        f"实际 {change.seq}。影子推演与真实提交必须用同一组 seq。"
                    )
        return self._insert_batch(
            [(c.seq, c.type, c.payload) for c in staged],
            actor=admission.principal,
            admission=admission,
        )

    def _insert_batch(
        self,
        items: Iterable[tuple[int | None, str, Mapping[str, Any]]],
        *,
        actor: str,
        admission: Admission | None,
    ) -> tuple[Event, ...]:
        """`None` 表示「由存储层分配下一个 seq」；显式值则必须连续（受准入的提交走这条）。"""
        admission_json = canon_text(admission.to_dict()) if admission else None
        written: list[Event] = []
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT seq, chain FROM events ORDER BY seq DESC LIMIT 1"
                ).fetchone()
                expected = (int(row["seq"]) + 1) if row else 1
                prev_chain = str(row["chain"]) if row else GENESIS_CHAIN

                for requested_seq, event_type, payload in items:
                    if requested_seq is not None and requested_seq != expected:
                        raise StoreError(f"seq 期望 {expected}，得到 {requested_seq}")
                    seq = expected
                    digest = payload_hash(dict(payload))
                    event = Event.build(
                        seq=seq,
                        event_type=event_type,
                        payload=payload,
                        payload_sha256=digest,
                        prev_chain=prev_chain,
                        actor=actor,
                        admission=admission,
                    )
                    self._conn.execute(
                        "INSERT INTO events (seq, event_id, type, actor, payload_json,"
                        " payload_sha256, tick, prev_chain, chain, admission_json)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (
                            event.seq,
                            event.event_id,
                            event.type,
                            event.actor,
                            canon_text(dict(event.payload)),
                            event.payload_sha256,
                            event.tick,
                            event.prev_chain,
                            event.chain,
                            admission_json,
                        ),
                    )
                    prev_chain = event.chain
                    expected += 1
                    written.append(event)
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
        return tuple(written)

    def write_snapshot_blob(self, seq: int, blob: str, blob_sha256: str) -> None:
        """只写字节，不记锚点。中间崩溃的窗口里这份快照不可信，应回落全量重放。"""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    "INSERT OR REPLACE INTO snapshots (seq, blob, blob_sha256) VALUES (?,?,?)",
                    (seq, blob, blob_sha256),
                )
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def record_anchor(self, snapshot_seq: int, blob_sha256: str, state_hash: str) -> Event:
        return self.record_fact(
            "snapshot_written",
            {"seq": snapshot_seq, "blob_sha256": blob_sha256, "state_hash": state_hash},
        )

    # ------------------------------------------------------------------ 仅供测试/工具
    def raw_connection(self) -> sqlite3.Connection:
        """给测试制造「外部篡改」用。业务代码不应调用。"""
        return self._conn


def _row_to_event(row: sqlite3.Row) -> Event:
    admission_raw = row["admission_json"]
    admission = None
    if admission_raw:
        data = json.loads(admission_raw)
        admission = Admission(
            proposal_id=data["proposal_id"],
            principal=data["principal"],
            proposal_type=data["proposal_type"],
            based_on_version=int(data["based_on_version"]),
            decided_at_seq=int(data["decided_at_seq"]),
            layer=data["layer"],
            receipt_id=data.get("receipt_id"),
        )
    return Event(
        seq=int(row["seq"]),
        event_id=str(row["event_id"]),
        type=str(row["type"]),
        actor=str(row["actor"]),
        payload=json.loads(row["payload_json"]),
        tick=int(row["tick"]),
        payload_sha256=str(row["payload_sha256"]),
        prev_chain=str(row["prev_chain"]),
        chain=str(row["chain"]),
        admission=admission,
    )


def _row_to_snapshot(row: sqlite3.Row | None) -> Snapshot | None:
    if row is None:
        return None
    return Snapshot(seq=row["seq"], blob=row["blob"], blob_sha256=row["blob_sha256"])
