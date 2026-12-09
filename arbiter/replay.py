"""状态重建（W1 核心）。

两条路径，一条用来看，一条用来验：

    replay_from_snapshot  「最近快照 + 尾部」   —— 启动时的快路径
    replay_from_genesis   「从 GENESIS_STATE」  —— 校验时的慢路径，**唯一有鉴别力的那条**

它们在正常情况下必须给出同一个 `state_hash`。区别在于：
前者会信任快照，后者不会。所以**校验永远走后者**（TDD 2.7 的教训）。

本模块**不 import 任何域包**（对应 TDD 4.4 的结构测试）。
域包通过 `DomainPackLike` 协议被注入，反序列化由 pack 自己的 `from_dict` 负责。
"""

from __future__ import annotations

import json
from typing import Any, Protocol

from .canonical import canon_text, sha256_hex
from .models import Event, Snapshot
from .store import SqliteStore


class DomainPackLike(Protocol):
    """W1 只需要 pack 的这四样。完整的 DomainPack 协议在 W2 才用得上。"""

    GENESIS: Any

    def apply(self, state: Any, event: Event) -> Any: ...

    def to_dict(self, state: Any) -> dict[str, Any]: ...

    def from_dict(self, raw: dict[str, Any]) -> Any: ...

    def state_hash(self, state: Any) -> str: ...


def replay_from_genesis(
    store: SqliteStore, pack: DomainPackLike, upto_seq: int | None = None
) -> Any:
    """从常量起点重放。**不读任何快照**——这正是它的鉴别力来源。"""
    state = pack.GENESIS
    for event in store.iter_events():
        if upto_seq is not None and event.seq > upto_seq:
            break
        state = pack.apply(state, event)
    return state


def replay_from_snapshot(
    store: SqliteStore, pack: DomainPackLike, upto_seq: int | None = None
) -> tuple[Any, int]:
    """「最近快照 + 尾部重放」。返回 (state, 快照起点 seq)。

    只在快照**有锚点**时才信任它：没有锚点的快照可能来自一次崩溃的写入，
    内容不可知，宁可全量重放（此时返回的起点是 0）。
    """
    snapshot = store.latest_snapshot(upto_seq)
    if snapshot is None or store.anchor_for(snapshot.seq) is None:
        return replay_from_genesis(store, pack, upto_seq), 0

    state = pack.from_dict(json.loads(snapshot.blob))
    for event in store.iter_events():
        if event.seq <= snapshot.seq:
            continue
        if upto_seq is not None and event.seq > upto_seq:
            break
        state = pack.apply(state, event)
    return state, snapshot.seq


def checkpoint(store: SqliteStore, pack: DomainPackLike, state: Any) -> Event:
    """把当前状态落成快照，并把指纹记成一条事实（锚点）。

    顺序是「先落盘、后记锚」。中间崩溃时这份快照没有锚点 ⇒ 不可信 ⇒ 回落全量重放。
    反过来会让锚点指向不存在的文件，更难收拾。

    注意快照的序号取的是**日志位置**（当前 head），不是 `state.version`。
    两者在「刚拍过快照」之后会分开：`version` 是最后一个**改变业务状态**的事件序号，
    而快照必须记住它对应日志的哪一格，否则尾部重放会漏掉或多走事件。
    """
    head = store.head()
    snapshot_seq = head.seq if head is not None else 0

    blob = canon_text(pack.to_dict(state))
    blob_sha256 = f"sha256:v1:{sha256_hex(blob.encode('utf-8'))}"
    state_digest = pack.state_hash(state)
    if blob_sha256 != state_digest:
        # 健康情况下两者是同一个字符串，但它们是**独立算出来的**：
        # 一个从字节算，一个从状态对象算。不等说明 to_dict 与 state_hash 有分歧。
        raise AssertionError(
            "规范化字节与状态指纹不一致：to_dict/state_hash 的实现有分歧"
        )
    store.write_snapshot_blob(snapshot_seq, blob, blob_sha256)
    return store.record_anchor(
        snapshot_seq=snapshot_seq,
        blob_sha256=blob_sha256,
        state_hash=state_digest,
    )
