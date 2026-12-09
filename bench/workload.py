"""确定性负载生成。

它既不是内核也不是域包：它是**测试夹具**，所以单独放一层。

一条硬要求：生成结果必须在任何 `PYTHONHASHSEED` 下完全一致。
最容易踩的坑是 `set` 迭代顺序——它依赖字符串哈希，而哈希默认是随机化的。
所以这里所有集合遍历都先 `sorted()`。
"""

from __future__ import annotations

import random
from typing import Any, Mapping

EventSpec = tuple[str, Mapping[str, Any]]

_ACCOUNT_POOL = tuple(f"acct_{index:02d}" for index in range(8))


def make_events(seed: int = 42, count: int = 1_000) -> list[EventSpec]:
    """生成 `count` 条合法事件。同一个 seed 永远得到同一串事件。"""
    rng = random.Random(seed)
    opened: set[str] = set()
    events: list[EventSpec] = []

    for index in range(count):
        roll = rng.random()

        # 前 5% 或一个账户都没有时，开新户
        if roll < 0.05 or not opened:
            account = _ACCOUNT_POOL[rng.randrange(len(_ACCOUNT_POOL))]
            if account in opened:
                events.append(("annotated", {"text": f"备注-{index}"}))
            else:
                opened.add(account)
                events.append(("account_opened", {"account": account}))
            continue

        if roll < 0.85:
            # sorted() 是必须的：set 的迭代顺序随 PYTHONHASHSEED 变化
            account = sorted(opened)[rng.randrange(len(opened))]
            events.append(
                ("deposited", {"account": account, "amount": rng.randint(1, 500)})
            )
        else:
            events.append(("annotated", {"text": f"备注-{index}-{rng.randint(0, 999)}"}))

    return events
