"""W3 前置验收：Kernel 的进程内增量重放缓存。

四关：

    [1] 重复读取零 apply        连续读三次，apply 调用数必须是 0
    [2] 只应用新增尾部          追加 10 条只 apply 10 次；连续提交不发生全量重建
    [3] 指纹一致                缓存路径 == 从 genesis 独立重放；且 W1 固定指纹未变
    [4] W2 门禁复跑             缓存不能改变任何准入行为

验收用**重放条数**，不用墙钟——apply 次数是行为证据，毫秒数只是环境噪声。
计时表单独列出，只做参考。

用法： python scripts/replay_cache_acceptance.py
"""

from __future__ import annotations

import io
import os
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

W1_PINNED = "sha256:v1:ff4f9162b337741a9747b28700a45bdb3866e05b7151fb9c5961a91777315842"
SCALE = 10_000


def _setup_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass


def _build(scale: int = SCALE):
    from arbiter import Kernel, SqliteStore
    from bench.workload import make_events
    from packs import ledger

    tmp = tempfile.TemporaryDirectory(prefix="arbiter-cache-")
    store = SqliteStore(Path(tmp.name) / "scale.db")
    for event_type, payload in make_events(seed=42, count=scale):
        store.append(event_type, payload)
    return tmp, store, Kernel(store, ledger), ledger


# ---------------------------------------------------------------------- [1]
def gate_repeat_reads_do_nothing() -> tuple[bool, str]:
    tmp, store, kernel, _ = _build()
    try:
        kernel.state()
        first_apply = kernel.replay_stats.applies
        kernel.replay_stats.reset()

        for _ in range(3):
            kernel.state()

        if kernel.replay_stats.applies != 0:
            return False, f"重复读取仍执行了 {kernel.replay_stats.applies} 次 apply"
        if kernel.replay_stats.full_builds != 0:
            return False, "重复读取触发了全量重建"
        return True, f"首次 apply {first_apply} 次，随后连续 3 次读取 apply 0 次"
    finally:
        store.close()
        tmp.cleanup()


# ---------------------------------------------------------------------- [2]
def gate_tail_only_work() -> tuple[bool, str]:
    from arbiter import Principal, Proposal

    tmp, store, kernel, _ = _build(scale=500)
    try:
        kernel.state()
        kernel.replay_stats.reset()

        # (a) 系统追加一批
        for index in range(10):
            store.append("annotated", {"text": f"追加-{index}"})
        kernel.state()
        appended = kernel.replay_stats.applies
        if appended != 10:
            return False, f"追加 10 条却 apply 了 {appended} 次"

        # (b) 连续提交：每次只补上「上一次提交」产生的那一条
        ada = Principal("ada")
        kernel.propose(ada, Proposal("c0", "open_account", {"account": "ada"}))
        kernel.replay_stats.reset()
        for index in range(5):
            kernel.propose(
                ada, Proposal(f"c{index + 1}", "deposit", {"account": "ada", "amount": 1})
            )
        committed_applies = kernel.replay_stats.applies
        if kernel.replay_stats.full_builds != 0:
            return False, "连续提交触发了全量重建"
        if committed_applies > 5:
            return False, f"连续 5 次提交却 apply 了 {committed_applies} 次（退化成全量重放）"

        return True, (
            f"追加 10 条 → apply {appended} 次；"
            f"连续 5 次提交 → apply {committed_applies} 次、全量重建 0 次"
        )
    finally:
        store.close()
        tmp.cleanup()


# ---------------------------------------------------------------------- [3]
def gate_fingerprint_matches() -> tuple[bool, str]:
    tmp, store, kernel, ledger = _build()
    try:
        cached = kernel.state()
        kernel.replay_stats.reset()
        independent = kernel.independent_state()

        cached_hash = ledger.state_hash(cached)
        independent_hash = ledger.state_hash(independent)

        if cached_hash != independent_hash:
            return False, f"缓存与独立重放分叉：{cached_hash} vs {independent_hash}"
        if cached_hash != W1_PINNED:
            return False, f"W1 固定指纹变了：{cached_hash}"
        if kernel.replay_stats.applies != SCALE:
            return False, f"独立重放应执行 {SCALE} 次 apply，实际 {kernel.replay_stats.applies}"
        return True, f"{SCALE} 事件，缓存 == 独立重放 == W1 固定指纹（{cached_hash[12:28]}…）"
    finally:
        store.close()
        tmp.cleanup()


# ---------------------------------------------------------------------- [4]
def gate_unit_suite() -> tuple[bool, str]:
    loader = unittest.TestLoader()
    suite = loader.discover(start_dir=str(_ROOT / "tests"), top_level_dir=str(_ROOT))
    buffer = io.StringIO()
    result = unittest.TextTestRunner(stream=buffer, verbosity=0).run(suite)
    bad = len(result.failures) + len(result.errors)
    if bad:
        return False, f"{result.testsRun} 个用例，失败 {bad}｜" + " / ".join(
            buffer.getvalue().strip().splitlines()[-6:]
        )
    return True, f"{result.testsRun} 个用例全部通过"


def gate_w2_regression() -> tuple[bool, str]:
    script = _ROOT / "scripts" / "w2_acceptance.py"
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    with tempfile.TemporaryDirectory() as tmp:
        log = Path(tmp) / "w2.log"
        with log.open("w", encoding="utf-8") as handle:
            code = subprocess.run(
                [sys.executable, str(script)],
                cwd=str(_ROOT),
                env=env,
                stdout=handle,
                stderr=subprocess.STDOUT,
                timeout=900,
                check=False,
            ).returncode
        text = log.read_text(encoding="utf-8")
    tail = [line for line in text.strip().splitlines() if line.strip()][-3:]
    if code != 0:
        return False, "W2 门禁复跑未通过｜" + " / ".join(tail)
    return True, tail[-1].strip() if tail else "W2 门禁通过"


# ---------------------------------------------------------------------- 计时
def timing_table() -> list[str]:
    tmp, store, kernel, _ = _build()
    lines = []
    try:
        t0 = time.perf_counter()
        kernel.state()
        cold = (time.perf_counter() - t0) * 1000

        warm = []
        for _ in range(5):
            t0 = time.perf_counter()
            kernel.state()
            warm.append((time.perf_counter() - t0) * 1000)

        store.append("annotated", {"text": "增量"})
        t0 = time.perf_counter()
        kernel.state()
        incremental = (time.perf_counter() - t0) * 1000

        lines.append(f"  冷读（全量构建）      {cold:8.1f} ms")
        lines.append(
            f"  热读（零 apply）×5    中位 {statistics.median(warm):6.3f} ms"
            f"  （最大 {max(warm):.3f}）"
        )
        lines.append(f"  增量读（尾部 1 条）    {incremental:8.3f} ms")
        lines.append(f"  规模                  {store.event_count():,} 事件")
    finally:
        store.close()
        tmp.cleanup()
    return lines


def main() -> int:
    _setup_console()
    print("Arbiter · W3 前置 · 增量重放缓存")
    print("=" * 72)

    checks = [
        ("[1] 重复读取零 apply", gate_repeat_reads_do_nothing),
        ("[2] 只应用新增尾部", gate_tail_only_work),
        ("[3] 指纹一致 + W1 固定指纹", gate_fingerprint_matches),
        ("[4] 全量单测", gate_unit_suite),
        ("[5] W2 门禁复跑", gate_w2_regression),
    ]

    results = []
    for name, fn in checks:
        print(f"\n▶ {name} …", flush=True)
        ok, detail = fn()
        results.append((name, ok))
        print(f"  {'PASS' if ok else 'FAIL'}  {detail}", flush=True)

    print("\n计时（仅供参考，不作为门禁）")
    for line in timing_table():
        print(line)

    passed = sum(1 for _, ok in results if ok)
    print("\n" + "=" * 72)
    print(f"结果：{passed}/{len(results)} 关通过")
    all_ok = passed == len(results)
    print("缓存门禁：" + ("通过，可进 W3" if all_ok else "未通过——停下，先修"))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
