"""正常回放 / L1 拒绝 / L1 通过但 L2 拒绝 —— W1 的三条固定路径。

这三条路径是 W1 验收的第一关，比一万事件更重要：**它们证明校验有鉴别力**。
一个永远返回 PASS 的校验，跑一万条事件也只会给你一万个 PASS。
"""

from __future__ import annotations

import unittest

from arbiter.canonical import canon_text, sha256_hex
from arbiter.replay import checkpoint, replay_from_genesis, replay_from_snapshot
from arbiter.verify import verify_chain, verify_l1, verify_l2
from packs import ledger

from .support import FIXED_EVENTS, StoreFixture


class ReplayPathTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fixture = StoreFixture()
        self.store = self.fixture.store
        self.state = self.fixture.state
        checkpoint(self.store, ledger, self.state)

    def tearDown(self) -> None:
        self.fixture.close()

    # ---------------------------------------------------------------- 路径 1：正常
    def test_path1_normal_all_green(self) -> None:
        chain = verify_chain(self.store)
        l1 = verify_l1(self.store)
        l2 = verify_l2(self.store, ledger)

        self.assertEqual(chain.status, "pass", chain)
        self.assertEqual(l1.status, "pass", l1)
        self.assertEqual(l2.status, "pass", l2)

        # 两条重放路径必须给出同一个状态
        from_genesis = replay_from_genesis(self.store, ledger)
        from_snapshot, base_seq = replay_from_snapshot(self.store, ledger)
        self.assertEqual(base_seq, self.state.version)
        self.assertEqual(ledger.state_hash(from_genesis), ledger.state_hash(from_snapshot))
        self.assertEqual(ledger.to_dict(from_genesis), ledger.to_dict(self.state))

    # ---------------------------------------------------------------- 路径 2：L1 拒绝
    def test_path2_l1_rejects_when_only_blob_is_tampered(self) -> None:
        """反例 A：只改快照字节，不动锚点。

        L1 必须拒绝（字节对不上）。
        L2 必须**通过**——因为日志没动、重放正确。
        这个组合恰好证明了 L1 与 L2 测的不是同一件事。
        """
        blob = self.store.read_snapshot(self.state.version).blob
        self.fixture.tamper_blob(self.state.version, blob.replace("alice", "alicf"))

        l1 = verify_l1(self.store)
        l2 = verify_l2(self.store, ledger)

        self.assertEqual(l1.status, "fail", "只改快照字节，L1 必须拒绝")
        self.assertEqual(l2.status, "pass", "日志没动，L2 不应受影响")
        self.assertEqual(verify_chain(self.store).status, "pass")

    # ---------------------------------------------------------------- 路径 3：L2 拒绝
    def test_path3_l2_rejects_bad_snapshot_with_matching_anchor(self) -> None:
        """反例 B：构造一份错误快照，并让日志里的锚点与它匹配。

        模拟的是「带 bug 的 apply 写出快照、又照着它记了锚点」——这是 L1 完全看不见的情形。

        L1 必须**通过**（字节与锚点一致），L2 必须拒绝（独立重放对不上锚点）。
        **只有这一条才证明了「独立起点」这个设计有用。**
        """
        wrong = ledger.to_dict(self.state)
        wrong["accounts"][0][1] += 1  # 人为造一个业务上错误的状态
        wrong_blob = canon_text(wrong)
        # 一个「照着错误状态记锚点」的写入者，会把两个字段记成同一个值 —— 正是这里的情形
        wrong_digest = f"sha256:v1:{sha256_hex(wrong_blob.encode('utf-8'))}"

        self.store.write_snapshot_blob(self.state.version, wrong_blob, wrong_digest)
        self.store.record_anchor(
            snapshot_seq=self.state.version,
            blob_sha256=wrong_digest,
            state_hash=wrong_digest,
        )

        l1 = verify_l1(self.store)
        l2 = verify_l2(self.store, ledger)

        self.assertEqual(l1.status, "pass", "字节与锚点一致，L1 看不出问题——这正是它的盲区")
        self.assertEqual(l2.status, "fail", "独立重放必须发现锚点指向了一个错误状态")
        self.assertIn("不符", l2.detail)

    # ---------------------------------------------------------------- 附加
    def test_snapshot_without_anchor_is_not_trusted(self) -> None:
        """落盘成功但记锚之前崩溃：这份快照不可信，重放应回落到全量重放。

        W1 的选择是**直接回落到 genesis**，而不是退到上一份「有锚点」的快照。
        理由：这是罕见的异常路径，它必须走最保守的那条；性能优化留给 W6，
        届时快照会有投影游标，可以精确退到上一个已验证点。
        """
        blob = self.store.read_snapshot(self.state.version).blob
        self.store.write_snapshot_blob(9999, blob, "sha256:v1:" + sha256_hex(blob.encode()))

        l1 = verify_l1(self.store)
        self.assertEqual(l1.status, "skip")
        self.assertIn("没有锚点", l1.detail)

        state, base_seq = replay_from_snapshot(self.store, ledger)
        self.assertEqual(base_seq, 0, "无锚点的快照必须被忽略，回落到全量重放")
        self.assertEqual(ledger.state_hash(state), ledger.state_hash(self.state))

    def test_tampering_payload_breaks_chain(self) -> None:
        self.store.raw_connection().execute(
            "UPDATE events SET payload_json = ? WHERE seq = 3",
            ('{"account":"alice","amount":9999}',),
        )
        result = verify_chain(self.store)
        self.assertEqual(result.status, "fail")
        self.assertIn("payload", result.detail)


if __name__ == "__main__":
    unittest.main()
