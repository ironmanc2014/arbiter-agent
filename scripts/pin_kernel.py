"""更新内核 pin（E7 第一项）。

只在**明确承认**一次内核变更之后跑这个：

    python scripts/pin_kernel.py

它会打印新的 `KERNEL_FILES` 表，粘进 `tests/test_w7_kernel_pin.py`。
同时该去 TDD 修订记录里写清这次内核变更的原因——除了 ADR-016 那类架构决策，
内核不该因为某个领域的需求而改。
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from tests.test_w7_kernel_pin import KERNEL_FILES, current_kernel  # noqa: E402


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass

    actual = current_kernel()
    if actual == KERNEL_FILES:
        print("内核与 pin 一致，无需更新。")
        return 0

    changed = sorted(n for n in actual.keys() & KERNEL_FILES if actual[n] != KERNEL_FILES[n])
    added = sorted(actual.keys() - KERNEL_FILES)
    removed = sorted(KERNEL_FILES.keys() - actual)

    print("内核发生了变化：")
    if changed:
        print(f"  内容变了：{changed}")
    if added:
        print(f"  新增：{added}")
    if removed:
        print(f"  删除：{removed}")
    print("\n确认这次变更是有意的之后，把下面这张表粘进 tests/test_w7_kernel_pin.py：\n")
    print("KERNEL_FILES = {")
    for name in sorted(actual):
        print(f'    "{name}": "{actual[name]}",')
    print("}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
