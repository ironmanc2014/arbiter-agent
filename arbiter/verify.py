"""四层可检测性里的三层（链 / L1 / L2），对应 TDD 2.7。

一句话记住职责分工：

    chain   证明「日志没被改」
    L1      证明「快照文件没被换」        —— 比的是字节
    L2      证明「快照与独立重放一致」    —— 比的是状态

**L2 不是万能的**：`apply` 若有**一致**的缺陷，重放会忠实地重现同一个错误，
锚点与重放一致，L2 照样通过。业务语义只能靠黄金向量守（见 tests/test_golden_vectors.py）。
把这条写进代码注释，是为了防止三个月后的自己忘记。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from .canonical import payload_hash, sha256_hex
from .models import GENESIS_CHAIN
from .replay import DomainPackLike, replay_from_genesis
from .store import SqliteStore

Status = Literal["pass", "fail", "skip"]


@dataclass(frozen=True, slots=True)
class CheckResult:
    layer: str
    status: Status
    detail: str

    @property
    def ok(self) -> bool:
        return self.status != "fail"

    def __bool__(self) -> bool:
        return self.ok

    def __str__(self) -> str:
        mark = {"pass": "PASS", "fail": "FAIL", "skip": "SKIP"}[self.status]
        return f"[{mark}] {self.layer}: {self.detail}"


def verify_chain(store: SqliteStore) -> CheckResult:
    """逐条重算链哈希，并校验 payload 未被改动、seq 连续。"""
    prev = GENESIS_CHAIN
    expected_seq = 1
    for event in store.iter_events():
        if event.seq != expected_seq:
            return CheckResult(
                "chain", "fail", f"seq 不连续：期望 {expected_seq}，实际 {event.seq}"
            )
        if event.prev_chain != prev:
            return CheckResult(
                "chain", "fail", f"seq {event.seq} 的 prev_chain 与上一条不符"
            )
        # 独立重算 payload 指纹：能发现「只改了 payload_json 没改 sha」的篡改
        if payload_hash(dict(event.payload)) != event.payload_sha256:
            return CheckResult(
                "chain", "fail", f"seq {event.seq} 的 payload 与 payload_sha256 不符"
            )
        material = (
            f"{event.prev_chain}|{event.type}|{event.payload_sha256}|{event.event_id}"
        ).encode("utf-8")
        if f"sha256:v1:{sha256_hex(material)}" != event.chain:
            return CheckResult("chain", "fail", f"seq {event.seq} 的链哈希不符")
        prev = event.chain
        expected_seq += 1
    if expected_seq == 1:
        return CheckResult("chain", "skip", "日志为空")
    return CheckResult("chain", "pass", f"{expected_seq - 1} 条事件，链完整")


def verify_l1(store: SqliteStore) -> CheckResult:
    """廉价完整性校验：快照**字节**是否等于日志锚点记录的那份。

    O(1)。挡得住磁盘损坏与手工篡改，挡不住「用错误的 apply 写出的正确字节」。
    """
    snapshot = store.latest_snapshot()
    if snapshot is None:
        return CheckResult("L1", "skip", "没有快照")
    anchor = store.anchor_for(snapshot.seq)
    if anchor is None:
        return CheckResult(
            "L1", "skip", f"seq {snapshot.seq} 的快照没有锚点（可能是崩溃残留），视为不可信"
        )
    actual = f"sha256:v1:{sha256_hex(snapshot.blob.encode('utf-8'))}"
    if actual != anchor.blob_sha256:
        return CheckResult(
            "L1",
            "fail",
            f"快照字节与锚点不符：快照 {actual[:24]}… / 锚点 {anchor.blob_sha256[:24]}…",
        )
    return CheckResult("L1", "pass", f"seq {snapshot.seq} 快照字节与锚点一致")


def verify_l2(store: SqliteStore, pack: DomainPackLike) -> CheckResult:
    """独立起点校验：从 GENESIS_STATE 重放到锚点所在 seq，与锚点记录的 state_hash 比对。

    **不读快照。** 这是它与 L1 的根本区别，也是它唯一的价值。
    """
    anchor = store.latest_anchor()
    if anchor is None:
        return CheckResult("L2", "skip", "日志里没有锚点")
    state = replay_from_genesis(store, pack, upto_seq=anchor.snapshot_seq)
    actual = pack.state_hash(state)
    if actual != anchor.state_hash:
        return CheckResult(
            "L2",
            "fail",
            f"独立重放与锚点不符 @seq {anchor.snapshot_seq}："
            f"重放 {actual[:24]}… / 锚点 {anchor.state_hash[:24]}…",
        )
    return CheckResult(
        "L2", "pass", f"seq {anchor.snapshot_seq} 独立重放与锚点一致"
    )


def verify_all(store: SqliteStore, pack: DomainPackLike) -> list[CheckResult]:
    return [verify_chain(store), verify_l1(store), verify_l2(store, pack)]


def verify_admission_coverage(store: SqliteStore) -> CheckResult:
    """授权来源检查（W2）。

    链哈希只保证**内容**没被改，它证明不了「这笔写入被谁授权」。
    这条检查补的就是那个维度：每条带准入凭据的事件，都必须能在 `proposals` 表里
    找到同一主体、同一类型、且状态为 accepted 的提案。

    **它证明不了的事**（写在这里，因为 W4 会接手）：
    回执与提案的绑定是否真的在提交时校验过——那需要把准入结果也纳入可验证的账本，
    目前只有 `admission_json` 这一份自述。所以这一层是「一致性检查」，不是「密码学证明」。
    """
    admitted = 0
    system = 0
    problems: list[str] = []
    proposals_seen: set[str] = set()

    for event in store.iter_events():
        admission = event.admission
        if admission is None:
            # 系统路径（引导 / 压测 / 快照事实）。它们是允许存在的，但必须被数出来，
            # 否则「全部已授权」这句话就变成了自说自话。
            system += 1
            continue

        admitted += 1
        proposals_seen.add(admission.proposal_id)

        record = store.get_proposal(admission.proposal_id)
        if record is None:
            problems.append(f"seq {event.seq} 的提案 {admission.proposal_id} 不在提案表里")
            continue
        if record["principal"] != admission.principal:
            problems.append(
                f"seq {event.seq} 的主体不一致：事件 {admission.principal!r} / 提案 {record['principal']!r}"
            )
        if record["proposal_type"] != admission.proposal_type:
            problems.append(f"seq {event.seq} 的提案类型不一致")
        if record["status"] != "accepted":
            problems.append(
                f"seq {event.seq} 引用的提案状态是 {record['status']!r}，应为 accepted"
            )
        if admission.based_on_version > event.seq:
            problems.append(
                f"seq {event.seq} 的基线版本 {admission.based_on_version} 晚于自身位置"
            )

    if problems:
        return CheckResult("admission", "fail", "；".join(problems[:5]))
    if admitted == 0:
        return CheckResult("admission", "skip", f"没有带准入凭据的事件（系统事件 {system} 条）")
    return CheckResult(
        "admission",
        "pass",
        f"{admitted} 条已授权事件覆盖 {len(proposals_seen)} 份提案；系统事件 {system} 条",
    )


def assert_healthy(store: SqliteStore, pack: DomainPackLike) -> None:
    failures = [r for r in verify_all(store, pack) if not r.ok]
    if failures:
        raise AssertionError("；".join(str(r) for r in failures))
