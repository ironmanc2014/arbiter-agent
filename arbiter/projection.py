"""投影接口。

一个投影就是「能从事实层重算出来的东西」：记忆表、Git 工作区、索引、视图服务。
它们必须在提交之后被追上去，但**追赶失败不能连累提交**（TDD 2.8 R5）。

W5 之前，内核里硬编码了一句「如果这批事件里有 memory_written 就重建记忆表」。
那是能跑通的——但它把「有哪些投影」写死在了内核里，接第二个投影就要改内核。
这个接口就是为了把那句话从内核里挪出去。
"""

from __future__ import annotations

from typing import Any, Protocol, Sequence


class Projection(Protocol):
    """提交之后的追加动作。

    `refresh` 只做一件事：把投影追到 `store.head_seq()`。
    它不返回判定，也不允许抛错穿透——内核负责捕获并记进 `projection_errors`。
    """

    name: str

    def refresh(self, store: Any, events: Sequence[Any]) -> None: ...


class MemoryProjection:
    """记忆表：整表重建。慢，但「重建得出来」本身就是一次自检。"""

    name = "memory"

    def refresh(self, store: Any, events: Sequence[Any]) -> None:
        if any(event.type == "memory_written" for event in events):
            store.rebuild_memory()
