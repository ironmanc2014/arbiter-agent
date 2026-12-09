"""W1 验收门（对应 TDD Part VI 的 W1 一行）。

一个命令跑完四关：

    [1] 三条固定事件路径    正常回放 / L1 拒绝 / L1 通过但 L2 拒绝
    [2] 黄金向量            apply 的业务语义（手写期望状态）
    [3] 一万事件 × 3 环境   从 GENESIS_STATE 独立重放，指纹全等
    [4] 断网重放            禁用 socket 后重放，仍成功

[1][2] 由 unittest 覆盖，[3][4] 在本脚本内直接跑。
用法： python scripts/w1_acceptance.py
"""

from __future__ import annotations

import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import traceback
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

COUNT_SCALE = 10_000

ENVIRONMENTS = [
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

PROBE = _ROOT / "scripts" / "replay_probe.py"


def _setup_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 - 某些终端不支持
            pass


def gate_unit_tests() -> tuple[bool, str]:
    loader = unittest.TestLoader()
    suite = loader.discover(start_dir=str(_ROOT / "tests"), top_level_dir=str(_ROOT))
    # 收进内存而不是打到 stderr：既避免 PowerShell 把 stderr 当失败，
    # 也让失败详情能整段贴进结果里。
    buffer = io.StringIO()
    runner = unittest.TextTestRunner(stream=buffer, verbosity=0)
    started = time.perf_counter()
    result = runner.run(suite)
    elapsed = time.perf_counter() - started

    total = result.testsRun
    bad = len(result.failures) + len(result.errors)
    if bad:
        detail = buffer.getvalue().strip().splitlines()
        return False, f"{total} 个用例，失败 {bad}｜" + " / ".join(detail[-6:])
    return True, f"{total} 个用例全部通过，耗时 {elapsed:.1f}s"


def gate_scale_matrix() -> tuple[bool, str]:
    hashes: list[str] = []
    details: list[str] = []
    for index, extra in enumerate(ENVIRONMENTS, start=1):
        with tempfile.TemporaryDirectory(prefix="arbiter-accept-") as tmp:
            out = Path(tmp) / "result.json"
            env = {**os.environ, **extra, "PYTHONIOENCODING": "utf-8"}
            started = time.perf_counter()
            subprocess.run(
                [sys.executable, str(PROBE), str(out), str(COUNT_SCALE)],
                cwd=str(_ROOT),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=900,
                check=False,
            )
            elapsed = time.perf_counter() - started
            if not out.exists():
                return False, f"环境 {index} 未产出结果"
            data = json.loads(out.read_text(encoding="utf-8"))

        if not data.get("ok"):
            return False, f"环境 {index} 失败：{data.get('error', '')[:400]}"
        if data["count"] != COUNT_SCALE:
            return False, f"环境 {index} 事件数不符：{data['count']}"
        if data["hash_genesis_1"] != data["hash_genesis_2"]:
            return False, f"环境 {index} 内部两次重放不一致"
        if data["l2"] != "pass":
            return False, f"环境 {index} 的 L2 校验未通过"
        hashes.append(data["hash_genesis_1"])
        details.append(f"env{index}:{data['hash_genesis_1'][12:24]}…({elapsed:.1f}s)")

    if len(set(hashes)) != 1:
        return False, "三环境指纹不一致：" + " / ".join(hashes)
    return True, " ".join(details)


def gate_offline_replay() -> tuple[bool, str]:
    """禁用 socket 后重放。W1 没有模型调用，这一关的真正含义是「重放不依赖任何外部世界」。"""
    from unittest import mock

    from arbiter import SqliteStore, replay_from_genesis
    from bench.workload import make_events
    from packs import ledger

    try:
        with tempfile.TemporaryDirectory(prefix="arbiter-offline-") as tmp:
            store = SqliteStore(Path(tmp) / "offline.db")
            for event_type, payload in make_events(seed=42, count=2_000):
                store.append(event_type, payload)

            def _no_network(*_args: object, **_kwargs: object) -> None:
                raise AssertionError("重放期间试图联网")

            with (
                mock.patch.object(socket, "socket", side_effect=_no_network),
                mock.patch.object(socket, "create_connection", side_effect=_no_network),
            ):
                state = replay_from_genesis(store, ledger)
            digest = ledger.state_hash(state)
            store.close()
        return True, f"{state.version} 条事件，{digest[12:24]}…"
    except BaseException:  # noqa: BLE001
        return False, traceback.format_exc(limit=2).strip().splitlines()[-1]


def main() -> int:
    _setup_console()
    print("Arbiter · W1 验收门")
    print("=" * 62)

    checks = [
        ("[1][2] 三条固定路径 + 黄金向量", gate_unit_tests),
        (f"[3] {COUNT_SCALE} 事件 × 3 环境", gate_scale_matrix),
        ("[4] 断网重放", gate_offline_replay),
    ]

    results: list[tuple[str, bool, str]] = []
    for name, fn in checks:
        print(f"\n▶ {name} …", flush=True)
        ok, detail = fn()
        results.append((name, ok, detail))
        print(f"  {'PASS' if ok else 'FAIL'}  {detail}", flush=True)

    print("\n" + "=" * 62)
    passed = sum(1 for _, ok, _ in results if ok)
    print(f"结果：{passed}/{len(results)} 关通过")

    all_ok = passed == len(results)
    print("W1 门禁：" + ("通过，可进 W2" if all_ok else "未通过——停下，先修"))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
