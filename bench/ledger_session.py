"""构造固定长度的 ledger 会话历史，并给出可复用的任务锚点。

一条硬要求：**同一个任务必须能放进 1 / 10 / 50 轮历史里**，
所以每个锚点（第一笔存款、第一条备注）在做短历史时必须存在。
于是首轮就同时产生一笔存款和一条备注——这是刻意的，不是随手写的。
"""

from __future__ import annotations

import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from arbiter import Kernel, Principal, Proposal, SqliteStore
from packs import ledger


@dataclass(frozen=True, slots=True)
class SessionEvent:
    event_id: str
    turn: int
    type: str
    payload: Mapping[str, Any]
    line: str


@dataclass(frozen=True, slots=True)
class Session:
    turns: int
    events: tuple[SessionEvent, ...]
    first_deposit: str
    last_deposit: str
    first_annotate: str
    deposit_count: int
    balance: int

    def lines(self) -> tuple[str, ...]:
        return tuple(event.line for event in self.events)

    def event_ids(self) -> tuple[str, ...]:
        return tuple(event.event_id for event in self.events)


_TMP_DIRS: list[tempfile.TemporaryDirectory[str]] = []


@dataclass
class LiveSession:
    """会话 + 仍然打开的 store。W3 的装配需要读历史，所以 store 不能关。"""

    session: "Session"
    store: SqliteStore
    kernel: Kernel

    def close(self) -> None:
        self.store.close()


def build_live(turns: int) -> LiveSession:
    session, store, kernel = _build(turns)
    return LiveSession(session=session, store=store, kernel=kernel)


def build_session(turns: int) -> Session:
    """建一个 turns 轮的会话，返回后关闭 store（探针只需要事件本身）。"""
    session, store, _ = _build(turns)
    store.close()
    return session


def _build(turns: int) -> tuple[Session, SqliteStore, Kernel]:
    """建一个 turns 轮的会话。轮 t 产生：deposit(10t)，奇数轮再加一条备注。"""
    tmp = tempfile.TemporaryDirectory(prefix="arbiter-session-")
    _TMP_DIRS.append(tmp)
    store = SqliteStore(Path(tmp.name) / "session.db")
    kernel = Kernel(store, ledger)
    ada = Principal("ada")

    events: list[SessionEvent] = []
    first_deposit = ""
    last_deposit = ""
    first_annotate = ""
    deposit_count = 0
    balance = 0

    opened = kernel.propose(ada, Proposal("s_open", "open_account", {"account": "ada"}))
    assert opened.accepted, opened
    events.append(
        SessionEvent(opened.committed[0], 0, "account_opened", {"account": "ada"}, "t0 开户 ada")
    )

    for turn in range(1, turns + 1):
        amount = 10 * turn
        deposit = kernel.propose(
            ada, Proposal(f"s_dep_{turn}", "deposit", {"account": "ada", "amount": amount})
        )
        assert deposit.accepted, deposit
        event_id = deposit.committed[0]
        deposit_count += 1
        balance += amount
        first_deposit = first_deposit or event_id
        last_deposit = event_id
        events.append(
            SessionEvent(
                event_id, turn, "deposited", {"amount": amount}, f"t{turn} 存入 +{amount}"
            )
        )

        if turn % 2 == 1:
            text = f"第{turn}轮备忘"
            note = kernel.propose(
                ada, Proposal(f"s_note_{turn}", "annotate", {"text": text})
            )
            assert note.accepted, note
            note_id = note.committed[0]
            first_annotate = first_annotate or note_id
            events.append(
                SessionEvent(note_id, turn, "annotated", {"text": text}, f"t{turn} 备注：{text}")
            )

    return Session(
        turns=turns,
        events=tuple(events),
        first_deposit=first_deposit,
        last_deposit=last_deposit,
        first_annotate=first_annotate,
        deposit_count=deposit_count,
        balance=balance,
    ), store, kernel


def cleanup() -> None:
    while _TMP_DIRS:
        _TMP_DIRS.pop().cleanup()


def prefix(session: Session, turns: int) -> Session:
    """取同一会话的前 `turns` 轮，用来扫「预算从第几轮开始生效」。

    直接重建会话也行，但那是 O(n²) 次提案；前缀是纯计算，
    而且**锚点（第一笔存款 / 第一条备注）保持不变**——这正是任务要的。
    """
    if turns >= session.turns:
        return session
    kept = tuple(event for event in session.events if event.turn <= turns)
    deposits = [event for event in kept if event.type == "deposited"]
    notes = [event for event in kept if event.type == "annotated"]
    return Session(
        turns=turns,
        events=kept,
        first_deposit=deposits[0].event_id if deposits else "",
        last_deposit=deposits[-1].event_id if deposits else "",
        first_annotate=notes[0].event_id if notes else "",
        deposit_count=len(deposits),
        balance=sum(int(event.payload["amount"]) for event in deposits),
    )
