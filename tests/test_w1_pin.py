"""回归钉子：W2 不得改动 W1 的状态指纹。

已记录在 `docs/W1-acceptance.md` 的一万事件指纹是**对外承诺过**的数字。
W2 加了 `actor` 与 `admission` 两列，但**没有**把它们纳入链材料——
所以同一批事件推导出的状态指纹必须一字不差。

如果这条测试红了，只有两种可能：
    1. 链材料被改了（那 W1 的验收记录就作废了，必须重新发布）；
    2. `apply` 被改了（那是改业务语义，属于架构级变更）。

两种都不该悄悄发生。
"""

from __future__ import annotations

import unittest

from arbiter import checkpoint, replay_from_genesis, replay_from_snapshot
from arbiter.verify import verify_all
from bench.workload import make_events
from packs import ledger

from .support import StoreFixture

# 取自 docs/W1-acceptance.md（W1 验收时实测）
W1_2000_EVENTS = (
    "sha256:v1:9cc840f033deff8df727956d8e77a91ab3ea66564917dc38c8fee5a872010674"
)


class W1CompatibilityTests(unittest.TestCase):
    def test_w1_fingerprint_is_unchanged(self) -> None:
        fixture = StoreFixture(make_events(seed=42, count=2_000))
        try:
            self.assertEqual(ledger.state_hash(fixture.state), W1_2000_EVENTS)
        finally:
            fixture.close()

    def test_w1_verification_still_green(self) -> None:
        fixture = StoreFixture(make_events(seed=42, count=1_000))
        try:
            checkpoint(fixture.store, ledger, fixture.state)
            for result in verify_all(fixture.store, ledger):
                self.assertEqual(result.status, "pass", str(result))
            from_snapshot, _ = replay_from_snapshot(fixture.store, ledger)
            self.assertEqual(ledger.state_hash(from_snapshot), ledger.state_hash(fixture.state))
        finally:
            fixture.close()


if __name__ == "__main__":
    unittest.main()
