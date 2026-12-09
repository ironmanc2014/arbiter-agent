"""黄金向量：手写期望状态，检验 `apply` 的**业务语义**。

为什么单独存在：L1 / L2 都只能证明「记录与重算一致」，证明不了「规则写对了」。
如果 `apply` 把存款写成了扣款，重放会忠实地重现这个错误，L2 照样 PASS。
（这条盲区写在 TDD 8.2，并且是 v2.0 §2.7 说反了的地方。）

所以这里的期望值是**手算的**，不是从代码跑出来再粘回去的——
从输出反推期望，是让测试永远变绿的最快方法。
"""

from __future__ import annotations

import unittest
from typing import Any

from arbiter.replay import replay_from_genesis
from packs import ledger

from .support import StoreFixture


class GoldenVectorTests(unittest.TestCase):
    def _run(self, events: list[tuple[str, Any]]) -> dict[str, Any]:
        fixture = StoreFixture([])
        try:
            for event_type, payload in events:
                fixture.store.append(event_type, payload)
            state = replay_from_genesis(fixture.store, ledger)
            return ledger.to_dict(state)
        finally:
            fixture.close()

    def test_vector_a_deposits_and_note(self) -> None:
        events = [
            ("account_opened", {"account": "alice"}),
            ("account_opened", {"account": "bob"}),
            ("deposited", {"account": "alice", "amount": 120}),
            ("annotated", {"text": "第一笔：120"}),
            ("deposited", {"account": "bob", "amount": 40}),
        ]
        self.assertEqual(
            self._run(events),
            {
                "version": 5,
                "accounts": [["alice", 120], ["bob", 40]],
                "notes": ["第一笔：120"],
            },
        )

    def test_vector_b_unicode_identifiers(self) -> None:
        """账户名与备注含 CJK / 希腊字母 / emoji：规范化不能把它们弄丢。"""
        events = [
            ("account_opened", {"account": "商户-α"}),
            ("deposited", {"account": "商户-α", "amount": 7}),
            ("annotated", {"text": "备注：α β 中文 🚀"}),
        ]
        self.assertEqual(
            self._run(events),
            {
                "version": 3,
                "accounts": [["商户-α", 7]],
                "notes": ["备注：α β 中文 🚀"],
            },
        )

    def test_vector_c_genesis_is_empty(self) -> None:
        self.assertEqual(
            self._run([]),
            {"version": 0, "accounts": [], "notes": []},
        )

    def test_vector_d_order_of_events_matters(self) -> None:
        """顺序被违反时，系统必须**拒绝**，而不是默默接受。

        「换顺序得到不同状态」这个断言太弱——真正的答案是：存款先于开户时，
        `apply` 必须抛错。重放之所以可复现，一半靠这个严格性。
        """
        opened = ("account_opened", {"account": "zoe"})
        deposit = ("deposited", {"account": "zoe", "amount": 5})
        forward = self._run([opened, deposit])
        self.assertEqual(forward["accounts"], [["zoe", 5]])

        with self.assertRaises(ledger.DomainError):
            self._run([deposit, opened])

    def test_vector_e_accounts_are_sorted(self) -> None:
        """账户表按名排序：属于规范形态，不属于业务规则，但必须稳定。"""
        events = [
            ("account_opened", {"account": "zoe"}),
            ("account_opened", {"account": "amy"}),
            ("account_opened", {"account": "moe"}),
        ]
        result = self._run(events)
        self.assertEqual([name for name, _ in result["accounts"]], ["amy", "moe", "zoe"])


if __name__ == "__main__":
    unittest.main()
