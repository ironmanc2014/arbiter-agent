"""一万事件级重放 + 三环境一致性。

这两件事放在一起，是因为它们证明的是同一句话：
**重放结果与「这台机器怎么摆」无关。**

环境维度选的是最容易把确定性打穿的三样：
    PYTHONHASHSEED  —— dict/set 迭代顺序
    TZ              —— 任何偷偷取本地时间的地方
    LC_ALL / LANG   —— 数字与排序的 locale 依赖
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from arbiter.replay import checkpoint, replay_from_genesis, replay_from_snapshot
from arbiter.verify import verify_all
from bench.workload import make_events
from packs import ledger

from .support import StoreFixture

_ROOT = Path(__file__).resolve().parent.parent
_PROBE = _ROOT / "scripts" / "replay_probe.py"

_ENVIRONMENTS = [
    {"PYTHONHASHSEED": "0", "TZ": "UTC", "LC_ALL": "C", "LANG": "C"},
    {
        "PYTHONHASHSEED": "1",
        "TZ": "Asia/Shanghai",
        "LC_ALL": "zh_CN.UTF-8",
        "LANG": "zh_CN.UTF-8",
    },
    {
        "PYTHONHASHSEED": "424242",
        "TZ": "America/New_York",
        "LC_ALL": "de_DE.UTF-8",
        "LANG": "de_DE.UTF-8",
    },
]


def run_probe(count: int, extra_env: dict[str, str]) -> dict:
    """在子进程里跑一次「生成 → 追加 → 重放 → 校验」，结果写文件读回来。

    刻意不用管道捕获 stdout：子进程把结果写成 JSON 文件，父进程读文件。
    这样既不依赖控制台编码，也不依赖管道行为。
    """
    with tempfile.TemporaryDirectory(prefix="arbiter-probe-") as tmp:
        out = Path(tmp) / "result.json"
        env = {**os.environ, **extra_env, "PYTHONIOENCODING": "utf-8"}
        proc = subprocess.run(
            [sys.executable, str(_PROBE), str(out), str(count)],
            cwd=str(_ROOT),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=300,
        )
        if not out.exists():
            raise AssertionError(f"探测脚本没有产出结果（exit={proc.returncode}）")
        return json.loads(out.read_text(encoding="utf-8"))


class ScaleTests(unittest.TestCase):
    def test_two_thousand_events_replay_is_stable(self) -> None:
        """快速回归版。完整的一万条在 scripts/w1_acceptance.py 里跑。"""
        fixture = StoreFixture(make_events(seed=42, count=2_000))
        try:
            first = replay_from_genesis(fixture.store, ledger)
            second = replay_from_genesis(fixture.store, ledger)
            self.assertEqual(ledger.state_hash(first), ledger.state_hash(second))

            checkpoint(fixture.store, ledger, first)
            from_snapshot, base = replay_from_snapshot(fixture.store, ledger)
            self.assertEqual(base, first.version)
            self.assertEqual(
                ledger.state_hash(from_snapshot),
                ledger.state_hash(first),
                "快照路径与 genesis 路径必须给出同一个状态",
            )
            for result in verify_all(fixture.store, ledger):
                self.assertEqual(result.status, "pass", str(result))
        finally:
            fixture.close()


class EnvironmentMatrixTests(unittest.TestCase):
    def test_three_environments_agree(self) -> None:
        count = 500  # 单元测试用小规模；一万条的版本见验收脚本
        hashes: list[str] = []
        for extra in _ENVIRONMENTS:
            result = run_probe(count, extra)
            self.assertTrue(
                result.get("ok"), f"环境 {extra} 下探测失败：{result.get('error')}"
            )
            self.assertEqual(result["count"], count)
            self.assertEqual(
                result["hash_genesis_1"],
                result["hash_genesis_2"],
                "同一环境内两次重放不一致——这就是不确定性",
            )
            self.assertEqual(result["l2"], "pass", "子进程里的 L2 校验未通过")
            hashes.append(result["hash_genesis_1"])

        self.assertEqual(
            len(set(hashes)), 1, f"三个环境给出了不同的状态指纹：{hashes}"
        )


if __name__ == "__main__":
    unittest.main()
