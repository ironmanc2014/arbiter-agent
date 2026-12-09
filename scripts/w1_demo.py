"""W1 演示：把「正常回放 / L1 拒绝 / L2 拒绝」三条路径打出来。

这个脚本是给**人**看的，不是给测试看的：测试断言结果，演示展示差异。
面试时它比一堆 PASS 更有说服力——因为反例 B 那一行会当场说明
「为什么便宜的哈希校验不够，非要从 genesis 重放」。

用法： python scripts/w1_demo.py
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from arbiter import SqliteStore  # noqa: E402
from arbiter.canonical import canon_text, sha256_hex  # noqa: E402
from arbiter.replay import checkpoint, replay_from_genesis  # noqa: E402
from arbiter.verify import verify_chain, verify_l1, verify_l2  # noqa: E402
from packs import ledger  # noqa: E402

EVENTS = [
    ("account_opened", {"account": "alice"}),
    ("account_opened", {"account": "bob"}),
    ("deposited", {"account": "alice", "amount": 120}),
    ("annotated", {"text": "第一笔：120"}),
    ("deposited", {"account": "bob", "amount": 40}),
]


class Scenario:
    """一套独立的小世界：自己的临时库，互不污染。"""

    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="arbiter-demo-")
        self.store = SqliteStore(Path(self._tmp.name) / "demo.db")
        for event_type, payload in EVENTS:
            self.store.append(event_type, payload)
        self.state = replay_from_genesis(self.store, ledger)
        checkpoint(self.store, ledger, self.state)

    def close(self) -> None:
        try:
            self.store.close()
        finally:
            self._tmp.cleanup()


def show(title: str, note: str = "") -> None:
    print(f"\n{title}")
    if note:
        print(f"  {note}")


def report(scenario: Scenario, expect: dict[str, str]) -> None:
    rows = [
        ("chain", verify_chain(scenario.store)),
        ("L1", verify_l1(scenario.store)),
        ("L2", verify_l2(scenario.store, ledger)),
    ]
    for name, result in rows:
        mark = {"pass": "PASS", "fail": "FAIL", "skip": "SKIP"}[result.status]
        hint = expect.get(name, "")
        arrow = f"   ← {hint}" if hint else ""
        print(f"  {name:<6}{mark}{arrow}")


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass

    print("Arbiter · W1 三条路径")
    print("=" * 64)
    print(f"事件：{len(EVENTS)} 条（开户 ×2 / 存款 ×2 / 备注 ×1）")

    # ---------------------------------------------------------------- 路径 1
    first = Scenario()
    try:
        digest = ledger.state_hash(first.state)
        print(f"终态：{ledger.to_dict(first.state)}")
        print(f"指纹：{digest}")
        show("路径 1 · 正常回放", "快照与锚点一致，两条重放路径给出同一个状态")
        report(first, {})
    finally:
        first.close()

    # ---------------------------------------------------------------- 路径 2
    second = Scenario()
    try:
        blob = second.store.read_snapshot(second.state.version).blob
        second.store.raw_connection().execute(
            "UPDATE snapshots SET blob = ? WHERE seq = ?",
            (blob.replace("alice", "alicf"), second.state.version),
        )
        show(
            "路径 2 · 反例 A：只改快照字节，不动锚点",
            "L1 必须拒绝；L2 必须通过——它们测的不是同一件事",
        )
        report(second, {"L1": "字节与锚点不符", "L2": "日志没动，重放仍然正确"})
    finally:
        second.close()

    # ---------------------------------------------------------------- 路径 3
    third = Scenario()
    try:
        wrong = ledger.to_dict(third.state)
        wrong["accounts"][0][1] += 1
        wrong_blob = canon_text(wrong)
        wrong_digest = f"sha256:v1:{sha256_hex(wrong_blob.encode('utf-8'))}"
        third.store.write_snapshot_blob(third.state.version, wrong_blob, wrong_digest)
        third.store.record_anchor(
            snapshot_seq=third.state.version,
            blob_sha256=wrong_digest,
            state_hash=wrong_digest,
        )
        print(
            "\n  注：这一步构造的是「快照被写错，锚点又照着错的内容记了下来」。\n"
            "      业务事件本身没动，所以独立重放仍能还原出正确状态——"
            "于是锚点与重放结果对不上。\n"
            "      日志没有被篡改，chain 依然 PASS。"
        )
        show(
            "路径 3 · 反例 B：错误快照 + 匹配的锚点",
            "L1 必须通过；L2 必须拒绝——这才是独立重放的存在理由",
        )
        report(third, {"L1": "字节与锚点一致，看不出问题", "L2": "独立重放对不上锚点"})
    finally:
        third.close()

    print("\n" + "=" * 64)
    print("结论：L1 证明「文件没被换」，L2 证明「记录没被写错」。")
    print("      只做 L1，反例 B 会永远绿着通过——这正是 v2.0 的漏洞。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
