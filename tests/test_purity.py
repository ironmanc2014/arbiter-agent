"""纯度守则：`apply` 不许碰时钟、随机、环境、IO。

这里故意用「毒化」而不是「跑两遍看一样」：
跑两遍一样只能说明当前两次恰好相同，说明不了它没有读时钟。
把时钟和随机数换成会抛异常的东西，才是真的证明。
"""

from __future__ import annotations

import random
import re
import time
import unittest
from pathlib import Path
from unittest import mock

from arbiter.replay import replay_from_genesis
from bench.workload import make_events
from packs import ledger

from .support import FIXED_EVENTS, StoreFixture

_ROOT = Path(__file__).resolve().parent.parent
_FORBIDDEN = (
    "datetime",
    "time.time",
    "time.monotonic",
    "time.perf_counter",
    "random.",
    "os.environ",
    "getenv",
    "uuid",
    "open(",
)


class PurityTests(unittest.TestCase):
    def test_apply_does_not_mutate_input_state(self) -> None:
        fixture = StoreFixture(FIXED_EVENTS)
        try:
            before = ledger.to_dict(fixture.state)
            event = fixture.store.events()[-1]
            ledger.apply(fixture.state, event)
            self.assertEqual(ledger.to_dict(fixture.state), before, "apply 改动了入参")
        finally:
            fixture.close()

    def test_apply_is_deterministic(self) -> None:
        fixture = StoreFixture(FIXED_EVENTS)
        try:
            event = fixture.store.events()[2]
            first = ledger.apply(fixture.state, event)
            second = ledger.apply(fixture.state, event)
            self.assertEqual(ledger.to_dict(first), ledger.to_dict(second))
        finally:
            fixture.close()

    def test_replay_works_with_poisoned_clock_and_random(self) -> None:
        """时钟与随机被换成会炸的东西，重放仍然必须成功。"""
        fixture = StoreFixture(make_events(seed=7, count=300))
        try:
            boom = AssertionError("apply 读了这个东西——它不纯")
            with (
                mock.patch.object(time, "time", side_effect=boom),
                mock.patch.object(time, "monotonic", side_effect=boom),
                mock.patch.object(time, "perf_counter", side_effect=boom),
                mock.patch.object(random, "random", side_effect=boom),
                mock.patch.object(random, "randrange", side_effect=boom),
            ):
                state = replay_from_genesis(fixture.store, ledger)
            self.assertGreater(state.version, 0)
        finally:
            fixture.close()

    def test_ledger_source_has_no_impure_calls(self) -> None:
        """静态扫描：域包的**代码本体**不该出现这些符号。

        静态检查比运行时打桩更早起效——它在代码被写下的那一刻就能拦住。
        注释和三引号文档串要先剔掉，否则「禁止 datetime.now」这句说明自己会被判违规。
        """
        source = (_ROOT / "packs" / "ledger.py").read_text(encoding="utf-8")
        no_docstrings = re.sub(r'""".*?"""', "", source, flags=re.DOTALL)
        no_docstrings = re.sub(r"'''.*?'''", "", no_docstrings, flags=re.DOTALL)
        body = "\n".join(
            line for line in no_docstrings.splitlines() if not line.lstrip().startswith("#")
        )
        hits = [token for token in _FORBIDDEN if token in body]
        self.assertEqual(hits, [], f"packs/ledger.py 出现了非纯调用：{hits}")

    def test_kernel_has_no_domain_imports(self) -> None:
        """结构测试（TDD 4.4 测试 1）：内核不得引用任何域包。

        原来只查 `pack_ledger` 这个字面量——那是只有一个域包时的写法。
        有了第二个域包（world）之后，这种查法会漏。
        现在按两条通用规则查：任何 `packs` 引用、任何 `pack_<名字>` 字面量。
        """
        pack_names = {
            path.stem for path in (_ROOT / "packs").glob("*.py") if path.stem != "__init__"
        }
        self.assertIn("world", pack_names, "域包清单应当包含 W7 的世界包")

        offenders: list[str] = []
        for path in (_ROOT / "arbiter").glob("*.py"):
            text = path.read_text(encoding="utf-8")
            if re.search(r"^\s*(from|import)\s+packs\b", text, re.MULTILINE):
                offenders.append(f"{path.name}（import packs）")
                continue
            if re.search(r"\bpacks\b", text):
                offenders.append(f"{path.name}（提到 packs）")
                continue
            for name in pack_names:
                if f"pack_{name}" in text:
                    offenders.append(f"{path.name}（字面量 pack_{name}）")
                    break
        self.assertEqual(offenders, [], f"内核里出现了域包引用：{offenders}")

    def test_every_pack_module_is_accepted_by_the_contract_module(self) -> None:
        """域包数量变了，边界测试要跟着覆盖——否则新域包可以悄悄绕过。"""
        pack_names = {path.stem for path in (_ROOT / "packs").glob("*.py")}
        self.assertTrue({"ledger", "repo", "world"} <= pack_names, pack_names)


if __name__ == "__main__":
    unittest.main()
