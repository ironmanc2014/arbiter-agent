"""W2 验收门（对应 TDD Part VI 的 W2 行）。

四关：

    [1] 全量单测              含 S1/S2/S3、PENDING、回执绑定、留档、W1 回归钉子
    [2] W1 指纹不变           一万事件重放指纹必须与 W1 记录一字不差
    [3] 授权覆盖              混合负载下每条已授权事件都能回溯到 accepted 提案
    [4] 拒绝零副作用          连续五种拒绝之后，业务事件数与状态版本纹丝不动

用法： python scripts/w2_acceptance.py
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

PROBE = _ROOT / "scripts" / "replay_probe.py"
COUNT = 10_000

# 取自 docs/W1-acceptance.md：W1 验收时实测的一万事件指纹
W1_PINNED = "sha256:v1:ff4f9162b337741a9747b28700a45bdb3866e05b7151fb9c5961a91777315842"


def _setup_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass


def gate_unit_tests() -> tuple[bool, str]:
    loader = unittest.TestLoader()
    suite = loader.discover(start_dir=str(_ROOT / "tests"), top_level_dir=str(_ROOT))
    buffer = io.StringIO()
    runner = unittest.TextTestRunner(stream=buffer, verbosity=0)
    started = time.perf_counter()
    result = runner.run(suite)
    elapsed = time.perf_counter() - started
    bad = len(result.failures) + len(result.errors)
    if bad:
        detail = buffer.getvalue().strip().splitlines()
        return False, f"{result.testsRun} 个用例，失败 {bad}｜" + " / ".join(detail[-6:])
    return True, f"{result.testsRun} 个用例全部通过，耗时 {elapsed:.1f}s"


def gate_w1_fingerprint() -> tuple[bool, str]:
    with tempfile.TemporaryDirectory(prefix="arbiter-w2-accept-") as tmp:
        out = Path(tmp) / "result.json"
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONHASHSEED": "0"}
        subprocess.run(
            [sys.executable, str(PROBE), str(out), str(COUNT)],
            cwd=str(_ROOT),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=900,
            check=False,
        )
        if not out.exists():
            return False, "探测脚本未产出结果"
        data = json.loads(out.read_text(encoding="utf-8"))

    if not data.get("ok"):
        return False, str(data.get("error", ""))[:300]
    actual = data["hash_genesis_1"]
    if actual != W1_PINNED:
        return False, f"指纹变了：{actual}"
    return True, f"{COUNT} 事件，指纹与 W1 记录一致（{actual[12:28]}…）"


def gate_admission_coverage() -> tuple[bool, str]:
    from arbiter import Kernel, Principal, Proposal, SqliteStore
    from arbiter.verify import verify_admission_coverage
    from packs import ledger

    with tempfile.TemporaryDirectory(prefix="arbiter-w2-cover-") as tmp:
        store = SqliteStore(Path(tmp) / "cover.db")
        try:
            kernel = Kernel(store, ledger)
            ada, boris = Principal("ada"), Principal("boris")

            # 系统路径写入两条（模拟引导数据）
            store.append("account_opened", {"account": "seeded_a"})
            store.append("account_opened", {"account": "seeded_b"})

            kernel.propose(ada, Proposal("p1", "open_account", {"account": "ada"}))
            kernel.propose(ada, Proposal("p2", "deposit", {"account": "ada", "amount": 10}))
            kernel.propose(boris, Proposal("p3", "open_account", {"account": "boris"}))
            kernel.propose(boris, Proposal("p4", "deposit", {"account": "boris", "amount": 5}))
            # 一条会被拒的
            rejected = kernel.propose(boris, Proposal("p5", "withdraw", {"account": "boris", "amount": 1}))
            if not rejected.rejected:
                return False, "预期被拒的提案居然通过了"

            result = verify_admission_coverage(store)
            if result.status != "pass":
                return False, str(result)
            if "4 条已授权事件" not in result.detail:
                return False, f"授权事件计数不符：{result.detail}"
            if "系统事件 2 条" not in result.detail:
                return False, f"系统事件计数不符：{result.detail}"
            return True, result.detail
        finally:
            store.close()


def gate_rejection_is_side_effect_free() -> tuple[bool, str]:
    from arbiter import Kernel, Principal, Proposal, SqliteStore
    from packs import ledger

    with tempfile.TemporaryDirectory(prefix="arbiter-w2-zero-") as tmp:
        store = SqliteStore(Path(tmp) / "zero.db")
        try:
            kernel = Kernel(store, ledger)
            ada, boris, auditor = Principal("ada"), Principal("boris"), Principal("auditor")
            kernel.propose(ada, Proposal("w1", "open_account", {"account": "ada"}))
            kernel.propose(ada, Proposal("w2", "deposit", {"account": "ada", "amount": 50}))

            before_events = store.event_count()
            before_state = kernel.state()
            before_hash = ledger.state_hash(before_state)

            attempts = [
                (ada, Proposal("r1", "withdraw", {"account": "ada", "amount": 80})),
                (boris, Proposal("r2", "withdraw", {"account": "ada", "amount": 5})),
                (ada, Proposal("r3", "teleport", {"to": "moon"})),
                (auditor, Proposal("r4", "deposit", {"account": "ada", "amount": 1})),
                (ada, Proposal("r5", "deposit", {"account": "ada", "amount": 1}, agent_id="boris")),
            ]
            layers = []
            for principal, proposal in attempts:
                verdict = kernel.propose(principal, proposal)
                if not verdict.rejected:
                    return False, f"{proposal.proposal_id} 预期被拒，实际 {verdict.status}"
                layers.append(verdict.layer)

            after_events = store.event_count()
            after_hash = ledger.state_hash(kernel.state())

            if after_events != before_events:
                return False, f"拒绝路径写了事件：{before_events} → {after_events}"
            if after_hash != before_hash:
                return False, "拒绝路径改变了状态指纹"

            return True, f"5 次拒绝（层 {','.join(layers)}），事件 {after_events} 条，指纹未变"
        finally:
            store.close()


def main() -> int:
    _setup_console()
    print("Arbiter · W2 验收门")
    print("=" * 66)

    checks = [
        ("[1] 全量单测", gate_unit_tests),
        ("[2] W1 指纹不变", gate_w1_fingerprint),
        ("[3] 授权覆盖", gate_admission_coverage),
        ("[4] 拒绝零副作用", gate_rejection_is_side_effect_free),
    ]

    results = []
    for name, fn in checks:
        print(f"\n▶ {name} …", flush=True)
        ok, detail = fn()
        results.append((name, ok))
        print(f"  {'PASS' if ok else 'FAIL'}  {detail}", flush=True)

    passed = sum(1 for _, ok in results if ok)
    print("\n" + "=" * 66)
    print(f"结果：{passed}/{len(results)} 关通过")
    all_ok = passed == len(results)
    print("W2 门禁：" + ("通过，可进 W3" if all_ok else "未通过——停下，先修"))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
