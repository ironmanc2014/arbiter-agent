"""测试夹具。只放共享的东西，不放断言。"""

from __future__ import annotations

import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from arbiter import Kernel, Principal, Proposal, SqliteStore, Verdict
from arbiter.replay import replay_from_genesis
from packs import ledger

EventSpec = tuple[str, Mapping[str, Any]]


@contextmanager
def temporary_env(values: Mapping[str, str]):
    """Only restore fixture keys; clearing Windows' environment drops unrelated empty variables."""
    previous = {key: os.environ.get(key) for key in values}
    try:
        os.environ.update(values)
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

# 五条固定事件：两条开户、两次存款、一条备注。
# 手算得出终态，所以黄金向量可以直接对照（见 test_golden_vectors.py）。
FIXED_EVENTS: list[EventSpec] = [
    ("account_opened", {"account": "alice"}),
    ("account_opened", {"account": "bob"}),
    ("deposited", {"account": "alice", "amount": 120}),
    ("annotated", {"text": "第一笔：120"}),
    ("deposited", {"account": "bob", "amount": 40}),
]


class StoreFixture:
    """一个临时库 + 已灌好事件 + 已重放好的状态。

    构造失败也要把连接关掉：Windows 上临时目录被占用会抛 PermissionError，
    那会把真正的错误信息埋掉。
    """

    def __init__(self, events: Iterable[EventSpec] = FIXED_EVENTS) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="arbiter-w1-")
        self.store = SqliteStore(Path(self._tmp.name) / "store.db")
        try:
            for event_type, payload in events:
                self.store.append(event_type, payload)
            self.state = replay_from_genesis(self.store, ledger)
        except BaseException:
            self.close()
            raise

    def append(self, events: Iterable[EventSpec]) -> "StoreFixture":
        for event_type, payload in events:
            self.store.append(event_type, payload)
        return self

    def replay(self):
        self.state = replay_from_genesis(self.store, ledger)
        return self.state

    def close(self) -> None:
        try:
            self.store.close()
        finally:
            self._tmp.cleanup()

    def tamper_blob(self, seq: int, new_blob: str) -> None:
        """模拟**外部**篡改：只改快照文件，不碰日志。

        用 raw 连接是刻意的——正常的 Store API 不该提供改快照的能力。
        """
        self.store.raw_connection().execute(
            "UPDATE snapshots SET blob = ? WHERE seq = ?", (new_blob, seq)
        )


class KernelFixture:
    """W2 的夹具：一个真 Kernel、三个主体、自动编号的提案。"""

    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="arbiter-w2-")
        self.path = Path(self._tmp.name) / "kernel.db"
        self.store = SqliteStore(self.path)
        self.kernel = Kernel(self.store, ledger)

        self.ada = Principal("ada")
        self.boris = Principal("boris")
        self.auditor = Principal("auditor")  # 有身份但无提案权
        self._counter = 0

    # ---- 便捷入口 ----
    def propose(
        self,
        principal: Principal,
        proposal_type: str,
        payload: Mapping[str, Any],
        *,
        evidence: Sequence[str] = (),
        agent_id: str | None = None,
        proposal_id: str | None = None,
    ) -> Verdict:
        self._counter += 1
        proposal = Proposal(
            proposal_id=proposal_id or f"prop_{self._counter:03d}",
            type=proposal_type,
            payload=payload,
            evidence=tuple(evidence),
            agent_id=agent_id,
        )
        return self.kernel.propose(principal, proposal)

    # ---- 观察 ----
    @property
    def state(self):
        return self.kernel.state()

    @property
    def version(self) -> int:
        return self.state.version

    def event_count(self) -> int:
        return self.store.event_count()

    def close(self) -> None:
        try:
            self.store.close()
        finally:
            self._tmp.cleanup()
