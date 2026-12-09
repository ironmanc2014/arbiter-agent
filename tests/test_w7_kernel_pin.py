"""E7 第一项：内核 0 行改动——把一次性比对变成常驻断言。

W7 开工时做过一次「开工前后比对 16 个文件的 SHA-256」，但那种比对只在那一刻成立。
此后任何人（包括我自己）改一行内核，都不会有人知道。

这个 pin 就是那一次的固化：

- 文件**内容**变了 → 红；
- 内核**多一个文件** → 红（新增内核文件同样是一次内核变更）；
- 内核**少一个文件** → 红。

红了不代表错——代表这次内核变更需要被**明确承认**。承认的方式：
在 TDD 修订记录里写清为什么改（若不是 ADR-016 那类架构决策，就不该改），
然后跑 `python scripts/pin_kernel.py` 更新下面的表。

域包（`packs/`）怎么改都不会碰这个 pin——这正是 E7 想守住的边界。
"""

from __future__ import annotations

import hashlib
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent

# 取自 W7 开工时（2026-12-08）的实测
KERNEL_FILES = {
    "__init__.py": "5f88a9cc9be62bdfec4a4e03fbeadec551a216946fe763f397ceec41ebce5a19",
    "canonical.py": "139d68e6e43f5f62d835bdbd6901b053d31a63766a71aa2781abb014ca41b74e",
    "composer.py": "18f11bccd38ffa111f2541794bd72632c6c93cbdd3da1b5dc919e140e815bfbd",
    "evidence.py": "63ae86acae810de3a0cc6269ece3861449d9ef2124e420bd6f4f40dac1e8d37e",
    "executor.py": "1edf2d0a5e0adda41ebf995e32297861eb2042604ac79bc2decf62bdb673da7d",
    "gate.py": "0af2acb39802c39d1b3ae60a90221079587b1ee697787d5f6c371a3e33874e41",
    "kernel.py": "0a24e611c3f8c8b2f7866718c360603b11afcaa9da83c5dc52a8a8bcbf38435b",
    "models.py": "c2d1747078dc95183ca41e6739d5f6a67d4c62fe854e5ec794df09365049f6ca",
    "projection.py": "3e263f71481c181313d07cf447cdabc22f353ccfce269fee28568366625fa68f",
    "reasoner.py": "0c602d743d308e090fbcb3c1f2ccce6110fe5a541dca74974d3e1be5d7e4b289",
    "reflector.py": "60d34523d3bc0037d181ffdf146454af2f76d7eaa37e57f4cd64a70132c9fdd9",
    "replay.py": "63b60c848de8b3f45a7c5ee08cb1b1a538cecd32495e1c7f9d2bcd26003aea8d",
    "store.py": "cc9da769fce1e7024106af4d969fd604724ac7ca76758269a9342b7eab5dd7ca",
    "tokenizer.py": "127e6d15e563a4af86305533732ddc74b5df511323a7496d185b267929d5b680",
    "tools.py": "0f41ff7c4333f5f99bf5fabe0faa68e1f42bb4f9cda01237b31359cc7f44fa4a",
    "verify.py": "4a712ca46682aa00f81bcf5649b652bca1aa28a9faa05360d356eb9471613c0d",
}


def current_kernel() -> dict[str, str]:
    return {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted((_ROOT / "arbiter").glob("*.py"))
    }


class KernelSurfaceTests(unittest.TestCase):
    def test_kernel_files_are_unchanged(self) -> None:
        actual = current_kernel()

        changed = sorted(
            name for name in actual.keys() & KERNEL_FILES.keys()
            if actual[name] != KERNEL_FILES[name]
        )
        added = sorted(actual.keys() - KERNEL_FILES.keys())
        removed = sorted(KERNEL_FILES.keys() - actual.keys())

        detail = []
        if changed:
            detail.append(f"内容变了：{changed}")
        if added:
            detail.append(f"新增了内核文件：{added}")
        if removed:
            detail.append(f"删掉了内核文件：{removed}")
        self.assertEqual(
            detail,
            [],
            "内核发生了变化。若这是有意的（例如已写 ADR-016），"
            "先在 TDD 修订记录写清原因，再跑 scripts/pin_kernel.py 更新 pin；"
            "否则说明世界域的实现漏进了内核。",
        )

    def test_the_pin_covers_the_whole_kernel(self) -> None:
        """pin 不能只覆盖一部分——漏掉的文件等于没守。"""
        on_disk = {path.name for path in (_ROOT / "arbiter").glob("*.py")}
        self.assertEqual(on_disk, set(KERNEL_FILES), "pin 与磁盘上的内核文件不一致")

    def test_world_pack_is_not_part_of_the_kernel(self) -> None:
        """世界包是域包，不是内核。这条断言护住 E7 的方向。"""
        self.assertNotIn("world.py", KERNEL_FILES)
        self.assertTrue((_ROOT / "packs" / "world.py").exists(), "世界包应当存在")


if __name__ == "__main__":
    unittest.main()
