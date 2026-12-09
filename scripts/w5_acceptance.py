"""W5 验收门：记忆作为读模型。

六关：

    [1] 全量单测
    [2] 关键回归：私有记忆夹在存款之间，余额构成仍能列全
    [3] 摘要不能扩大可见范围
    [4] 投影可重建（两次重建一字不差）
    [5] 压缩率与证据覆盖
    [6] 回归 W1 指纹 / W2 / W3 / W4

用法： python scripts/w5_acceptance.py
"""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


def _setup_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass


def _world():
    from arbiter import Kernel, Principal, SqliteStore
    from arbiter.reflector import Reflector
    from packs import ledger

    tmp = tempfile.TemporaryDirectory(prefix="arbiter-w5-")
    store = SqliteStore(Path(tmp.name) / "w5.db")
    kernel = Kernel(store, ledger)
    return tmp, store, kernel, Reflector(kernel), Principal("ada"), Principal("boris")


# ---------------------------------------------------------------------- [1]
def _nested() -> bool:
    """嵌套运行标志：外层门禁已经在跑回归了，内层不必再跑一遍。

    没有这个开关，W5→W4→W3→W2→W1 会层层重跑一万事件重放，墙钟时间指数增长。
    回归的责任交给最外层，内层只验自己那一关。
    """
    return os.environ.get("ARBITER_NESTED_ACCEPTANCE") == "1"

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


# ---------------------------------------------------------------------- [2]
def gate_private_memory_between_deposits() -> tuple[bool, str]:
    from arbiter import Proposal
    from arbiter.evidence import EvidenceResolved, EvidenceView
    from packs import ledger

    tmp, store, kernel, reflector, ada, _ = _world()
    try:
        kernel.propose(ada, Proposal("a1", "open_account", {"account": "ada"}))
        kernel.propose(ada, Proposal("a2", "deposit", {"account": "ada", "amount": 10}))
        kernel.propose(ada, Proposal("a3", "deposit", {"account": "ada", "amount": 20}))
        reflected = reflector.reflect(reflector.propose_reflection("boris", "boris", []))
        kernel.propose(ada, Proposal("a4", "deposit", {"account": "ada", "amount": 30}))
        if not reflected.accepted:
            return False, f"记忆写入被拒：{reflected}"

        view = EvidenceView.build(store, ledger, ada, store.head_seq())
        whole_log = view.is_complete(1)
        business = view.is_complete_for(1, ledger.ACCOUNT_EVENT_TYPES)
        requirement = ledger.required_evidence(
            ledger.resolve_task("explain_balance", account="ada"), view
        )

        if whole_log:
            return False, "这个场景没有制造出断档，用例失去意义"
        if not business:
            return False, "按业务事件判定仍然不完整"
        if not isinstance(requirement, EvidenceResolved):
            return False, f"余额构成没有解析成功：{requirement}"
        if len(requirement.event_ids) != 3:
            return False, f"应列出 3 笔存款，实际 {len(requirement.event_ids)}"

        return True, (
            f"整段日志有断档（{not whole_log}），按业务事件完整；"
            f"3 笔存款全部列出"
        )
    finally:
        store.close()
        tmp.cleanup()


# ---------------------------------------------------------------------- [3]
def gate_no_laundering() -> tuple[bool, str]:
    from arbiter import Proposal

    tmp, store, kernel, reflector, ada, _ = _world()
    try:
        secret = kernel.propose(ada, Proposal("a1", "open_account", {"account": "ada"}))
        reflection = reflector.propose_reflection(
            "ada", "boris", [store.get_event(secret.committed[0])]
        )
        verdict = reflector.reflect(reflection)

        if not verdict.rejected:
            return False, "反馈器把 A 的私事写成了给 B 看的摘要"
        if verdict.layer != "s2":
            return False, f"应在 S2 被拒，实际 {verdict.layer}"
        if store.memory_rows():
            return False, "被拒的摘要落库了"
        return True, f"已在 {verdict.layer} 拒绝：{verdict.reason}"
    finally:
        store.close()
        tmp.cleanup()


# ---------------------------------------------------------------------- [4]
def gate_projection_rebuilds() -> tuple[bool, str]:
    from arbiter import Proposal

    tmp, store, kernel, reflector, ada, _ = _world()
    try:
        first = kernel.propose(ada, Proposal("a1", "open_account", {"account": "ada"}))
        for index in range(4):
            reflector.reflect(
                reflector.propose_reflection(
                    "ada", "ada", [store.get_event(first.committed[0])],
                    summary=f"第 {index} 版摘要",
                )
            )
        store.rebuild_memory()
        one = store.memory_rows()
        store.raw_connection().execute("DELETE FROM memory")
        store.rebuild_memory()
        two = store.memory_rows()

        if one != two:
            return False, "两次重建的结果不同"
        return True, f"{len(one)} 条记忆，两次重建一字不差"
    finally:
        store.close()
        tmp.cleanup()


# ---------------------------------------------------------------------- [5]
def gate_compression() -> tuple[bool, str]:
    from arbiter import Proposal
    from arbiter.tokenizer import default_counter
    from packs import ledger

    tmp, store, kernel, reflector, ada, _ = _world()
    try:
        kernel.propose(ada, Proposal("a0", "open_account", {"account": "ada"}))
        events = []
        for index in range(12):
            verdict = kernel.propose(
                ada, Proposal(f"d{index}", "deposit", {"account": "ada", "amount": 10 + index})
            )
            events.append(store.get_event(verdict.committed[0]))

        reflection = reflector.propose_reflection("ada", "ada", events)
        raw, summary = reflection.compression(default_counter(), events, ledger.render_event)
        ratio = summary / raw if raw else 1.0
        coverage = len(reflection.evidence_ids) / len(events)

        verdict = reflector.reflect(reflection)
        if not verdict.accepted:
            return False, f"记忆写入被拒：{verdict}"
        stored = store.memory_for("ada")[0]
        if len(stored.evidence) != len(events):
            return False, "落库后证据覆盖不全"
        if coverage < 1.0:
            return False, f"证据覆盖率 {coverage:.0%}"
        if ratio > 0.34:
            return False, f"压缩比不够：{ratio:.0%}"

        return True, (
            f"源 {raw} tok → 摘要 {summary} tok（{ratio:.0%}），"
            f"证据覆盖 {len(events)}/{len(events)}"
        )
    finally:
        store.close()
        tmp.cleanup()


# ---------------------------------------------------------------------- [6]
def gate_regression() -> tuple[bool, str]:
    if _nested():
        return True, "跳过（嵌套运行，回归由最外层负责）"
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "ARBITER_NESTED_ACCEPTANCE": "1"}
    passed = []
    for name in ("w1_acceptance.py", "w2_acceptance.py", "w3_acceptance.py", "w4_acceptance.py"):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "log.txt"
            with log.open("w", encoding="utf-8") as handle:
                code = subprocess.run(
                    [sys.executable, str(_ROOT / "scripts" / name)],
                    cwd=str(_ROOT),
                    env=env,
                    stdout=handle,
                    stderr=subprocess.STDOUT,
                    timeout=900,
                    check=False,
                ).returncode
            if code != 0:
                tail = log.read_text(encoding="utf-8").strip().splitlines()[-3:]
                return False, f"{name} 未通过｜" + " / ".join(tail)
            passed.append(name.split("_")[0].upper())
    return True, " / ".join(passed) + " 通过（含 W1 账本指纹）"


def main() -> int:
    _setup_console()
    print("Arbiter · W5 验收门（记忆读模型）")
    print("=" * 74)

    checks = [
        ("[1] 全量单测", gate_unit_suite),
        ("[2] 关键回归 · 私有记忆不打断余额构成", gate_private_memory_between_deposits),
        ("[3] 摘要不能扩大可见范围", gate_no_laundering),
        ("[4] 投影可重建", gate_projection_rebuilds),
        ("[5] 压缩率与证据覆盖", gate_compression),
        ("[6] 回归 W1–W4", gate_regression),
    ]

    results = []
    for name, fn in checks:
        print(f"\n▶ {name} …", flush=True)
        ok, detail = fn()
        results.append((name, ok))
        print(f"  {'PASS' if ok else 'FAIL'}  {detail}", flush=True)

    passed = sum(1 for _, ok in results if ok)
    print("\n" + "=" * 74)
    print(f"结果：{passed}/{len(results)} 关通过")
    all_ok = passed == len(results)
    print("W5 门禁：" + ("通过" if all_ok else "未通过——停下，先修"))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
