"""W3 前置 · 增量重放缓存的三条规矩。

每条规矩都对应一种「看起来没问题、其实错了」的实现：

    R1  缓存 == 从 genesis 重放        反例：拿 version 当游标，锚点事件被漏消费
    R2  一次准入只读一次 (state, head)  反例：旧状态配新日志头，影子 seq 错位
    R3  apply 全部成功后才发布          反例：半途抛错，缓存停在一个不存在的状态上

验收方式用**重放条数**，不用墙钟：apply 调用次数是行为证据，毫秒数只是环境噪声。
"""

from __future__ import annotations

import unittest

from arbiter import Kernel, SqliteStore, checkpoint
from arbiter.replay import replay_from_genesis
from packs import ledger

from .support import FIXED_EVENTS, KernelFixture, StoreFixture


class CacheBehaviourTests(unittest.TestCase):
    def setUp(self) -> None:
        self.fx = KernelFixture()
        for event_type, payload in FIXED_EVENTS:
            self.fx.store.append(event_type, payload)
        self.kernel = self.fx.kernel
        self.kernel.replay_stats.reset()

    def tearDown(self) -> None:
        self.fx.close()

    # ---------------------------------------------------------------- R1
    def test_first_read_is_one_full_build(self) -> None:
        self.kernel.state()
        self.assertEqual(self.kernel.replay_stats.full_builds, 1)
        self.assertEqual(self.kernel.replay_stats.applies, len(FIXED_EVENTS))

    def test_repeat_reads_apply_nothing(self) -> None:
        self.kernel.state()
        self.kernel.replay_stats.reset()

        for _ in range(3):
            self.kernel.state()

        self.assertEqual(self.kernel.replay_stats.applies, 0, "重复读取仍然在重放")
        self.assertEqual(self.kernel.replay_stats.full_builds, 0)

    def test_append_applies_only_the_tail(self) -> None:
        self.kernel.state()
        self.kernel.replay_stats.reset()

        self.fx.store.append("annotated", {"text": "新的尾部"})
        self.fx.store.append("annotated", {"text": "再来一条"})

        state = self.kernel.state()
        self.assertEqual(self.kernel.replay_stats.applies, 2, "应只应用新增的 2 条")
        self.assertEqual(len(state.notes), 3)

    def test_pending_anchor_advances_cursor(self) -> None:
        """快照锚点推进日志游标，但不改变业务状态。

        这正是「不能拿 state.version 当游标」的原因：锚点 seq 大于 version，
        用 version 当游标会导致锚点事件被反复消费，或者更糟——被跳过。
        """
        state = self.kernel.state()
        version_before = state.version
        checkpoint(self.fx.store, ledger, state)  # 追加一条 snapshot_written

        self.kernel.replay_stats.reset()
        again = self.kernel.state()

        self.assertEqual(self.kernel.replay_stats.applies, 1, "应当只应用那条锚点事件")
        self.assertEqual(again.version, version_before, "锚点不应改变业务版本")
        self.assertEqual(ledger.state_hash(again), ledger.state_hash(state))

        # 游标已推到锚点之后，再来一次应当是零工作量
        self.kernel.replay_stats.reset()
        self.kernel.state()
        self.assertEqual(self.kernel.replay_stats.applies, 0)

    def test_consecutive_commits_do_not_trigger_full_replay(self) -> None:
        """连续提交：每次只应用上一次提交产生的那一条，而不是全量重放。"""
        self.fx.propose(self.fx.ada, "open_account", {"account": "ada"})
        self.kernel.replay_stats.reset()

        for index in range(5):
            self.fx.propose(self.fx.ada, "deposit", {"account": "ada", "amount": index + 1})

        # 每次 propose 走进 _view 时，只需补上「上一次提交」的那 1 条
        self.assertEqual(self.kernel.replay_stats.full_builds, 0, "不应该发生全量重建")
        self.assertLessEqual(self.kernel.replay_stats.applies, 5)

    def test_cache_equals_independent_genesis_replay(self) -> None:
        self.fx.propose(self.fx.ada, "open_account", {"account": "ada"})
        self.fx.propose(self.fx.ada, "deposit", {"account": "ada", "amount": 70})
        self.fx.store.append("annotated", {"text": "系统插一条"})

        cached = self.kernel.state()
        independent = replay_from_genesis(self.fx.store, ledger)
        self.assertEqual(ledger.state_hash(cached), ledger.state_hash(independent))

    def test_counted_independent_replay_matches_canonical_one(self) -> None:
        """`Kernel.independent_state()` 自带计数，必须与规范实现给出同一个结果。"""
        self.fx.propose(self.fx.ada, "open_account", {"account": "ada"})
        self.fx.propose(self.fx.ada, "deposit", {"account": "ada", "amount": 3})

        counted = self.kernel.independent_state()
        canonical = replay_from_genesis(self.fx.store, ledger)
        self.assertEqual(ledger.state_hash(counted), ledger.state_hash(canonical))

    # ---------------------------------------------------------------- R2
    def test_proposal_reads_state_and_head_once(self) -> None:
        """一次准入只读一次 (state, head_seq)。"""
        calls: list[int] = []
        original = self.kernel._view  # noqa: SLF001 - 就是要盯住这个内部点

        def counting_view():
            result = original()
            calls.append(result[1])
            return result

        self.kernel._view = counting_view  # type: ignore[method-assign]
        try:
            verdict = self.fx.propose(self.fx.ada, "open_account", {"account": "zed"})
        finally:
            self.kernel._view = original  # type: ignore[method-assign]

        self.assertTrue(verdict.accepted, str(verdict))
        self.assertEqual(len(calls), 1, f"_view 被调用了 {len(calls)} 次，应当只有一次")
        self.assertEqual(calls[0], self.fx.store.head_seq() - 1)

    def test_receipt_reads_state_and_head_once(self) -> None:
        pending = self.fx.propose(
            self.fx.ada,
            "attested_deposit",
            {"account": "nope", "amount": 1, "attested_by": "auditor"},
        )
        self.assertTrue(pending.rejected, str(pending))

        self.fx.propose(self.fx.ada, "open_account", {"account": "ada"})
        pending = self.fx.propose(
            self.fx.ada,
            "attested_deposit",
            {"account": "ada", "amount": 5, "attested_by": "auditor"},
        )
        self.assertTrue(pending.pending, str(pending))

        # 先把版本号取出来再装计数器：`fx.version` 自己会读一次状态
        baseline = self.fx.version

        calls: list[int] = []
        original = self.kernel._view  # noqa: SLF001

        def counting_view():
            result = original()
            calls.append(result[1])
            return result

        self.kernel._view = counting_view  # type: ignore[method-assign]
        try:
            from arbiter import Receipt

            self.kernel.attach_receipt(
                pending.ticket_id,
                Receipt("rcpt", "attestation",
                        {"account": "ada", "amount": 5, "attested_by": "auditor"},
                        baseline_version=baseline),
            )
        finally:
            self.kernel._view = original  # type: ignore[method-assign]

        self.assertEqual(len(calls), 1, f"_view 被调用了 {len(calls)} 次")

    # ---------------------------------------------------------------- R3
    def test_failed_apply_does_not_publish_cache(self) -> None:
        """尾部里有坏事件时，apply 会抛错——缓存必须停在最后一个**有效**位置。"""
        good = self.kernel.state()
        good_hash = ledger.state_hash(good)
        cursor_before = self.kernel._cache.cursor  # noqa: SLF001

        # 绕过闸门写入一条结构性非法的事件（账户不存在）
        bad = self.fx.store.append("deposited", {"account": "ghost", "amount": 1})

        with self.assertRaises(ledger.DomainError):
            self.kernel.state()

        self.assertEqual(self.kernel._cache.cursor, cursor_before, "失败后缓存游标不该前进")
        self.assertEqual(ledger.state_hash(self.kernel._cache.state), good_hash)

        # 把坏事件删掉，缓存必须能恢复，且与独立重放一致
        self.fx.store.raw_connection().execute(
            "DELETE FROM events WHERE seq = ?", (bad.seq,)
        )
        recovered = self.kernel.state()
        self.assertEqual(ledger.state_hash(recovered), good_hash)

    def test_rollback_rebuilds_from_genesis(self) -> None:
        """日志被回滚（删事件）后游标越界，缓存必须丢弃重建。"""
        self.kernel.state()
        head = self.fx.store.head_seq()
        self.fx.store.raw_connection().execute(
            "DELETE FROM events WHERE seq > ?", (head - 2,)
        )

        self.kernel.replay_stats.reset()
        state = self.kernel.state()

        self.assertEqual(self.kernel.replay_stats.full_builds, 1, "越界时必须重建")
        self.assertEqual(state.version, self.fx.store.head_seq())
        self.assertEqual(
            ledger.state_hash(state),
            ledger.state_hash(replay_from_genesis(self.fx.store, ledger)),
        )


class CacheEquivalenceOnScaleTests(unittest.TestCase):
    """小规模但覆盖「加一批、读一次、再加一批」的循环。"""

    def test_incremental_matches_full_replay_over_many_rounds(self) -> None:
        from bench.workload import make_events

        fixture = StoreFixture([])
        try:
            store = fixture.store
            kernel = Kernel(store, ledger)
            events = make_events(seed=11, count=120)

            for start in range(0, len(events), 7):
                for event_type, payload in events[start : start + 7]:
                    store.append(event_type, payload)
                cached = kernel.state()
                independent = replay_from_genesis(store, ledger)
                self.assertEqual(
                    ledger.state_hash(cached),
                    ledger.state_hash(independent),
                    f"第 {start} 条之后缓存与独立重放分叉",
                )
        finally:
            fixture.close()


if __name__ == "__main__":
    unittest.main()
