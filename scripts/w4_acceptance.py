"""W4 验收门：Reasoner（脚本化传输层）+ S4a 执行器。

五关：

    [1] 全量单测
    [2] 路径 A：坏 JSON → 重试 → 成功（重试有限，错误留痕）
    [3] 路径 B：连续超时 → 预算耗尽 → 降级（不是抛异常，也不是无限重试）
    [4] S4a 三态：成功 / 检查失败 / 执行超时，**都经过 S4b 判定**
    [5] 回归 W1 / W2 / W3

用法： python scripts/w4_acceptance.py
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

CHECK = _ROOT / "scripts" / "checks" / "attestation_check.py"

TEMPLATE_TEXTS = dict(
    system="你是操作代理，只能提交提案。提案必须引用已提交事件作为证据。",
    tools="可用：check_balance(account)、recall(event_ids)。",
    contract='输出 JSON：{"type","payload","evidence":[...]}。',
)


def _setup_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass


def _assembly(turns: int = 10):
    from arbiter.composer import Composer, PromptTemplate
    from arbiter.evidence import EvidenceView
    from arbiter.models import Principal
    from bench.ledger_session import build_live
    from packs import ledger

    live = build_live(turns)
    view = EvidenceView.build(live.store, ledger, Principal("ada"), live.store.head_seq())
    assembly = Composer(ledger, PromptTemplate(**TEMPLATE_TEXTS), budget=2048, reserve=400).assemble(
        ledger.resolve_task("top_up", account="ada", target=200), view, live.kernel.state()
    )
    return live, assembly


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
def gate_retry_after_bad_json() -> tuple[bool, str]:
    from arbiter.reasoner import Reasoner
    from bench.scripted_model import BAD_JSON, ScriptedTransport, ok_response

    live, assembly = _assembly()
    try:
        target = sorted(assembly.evidence_ids)[0]
        good = ok_response("deposit", {"account": "ada", "amount": 10}, [target])
        transport = ScriptedTransport([BAD_JSON, good])
        outcome = Reasoner(transport, max_attempts=3).reason(assembly)

        if not outcome.ok:
            return False, f"没有在重试后成功：{outcome}"
        if outcome.attempts != 2:
            return False, f"尝试次数应为 2，实际 {outcome.attempts}"
        if not any("bad_json" in e for e in outcome.errors):
            return False, "第一次的坏 JSON 没有被记下来"
        return True, f"第 1 次坏 JSON，第 2 次成功；证据 {target}；共调用 {transport.calls} 次"
    finally:
        live.close()


# ---------------------------------------------------------------------- [3]
def gate_degrade_after_timeouts() -> tuple[bool, str]:
    from arbiter.reasoner import Reasoner, degrade_level
    from bench.scripted_model import TIMEOUT, ScriptedTransport

    live, assembly = _assembly()
    try:
        transport = ScriptedTransport([TIMEOUT] * 5)
        outcome = Reasoner(transport, max_attempts=3).reason(assembly)

        if outcome.ok:
            return False, "连续超时却成功了"
        if not outcome.degraded:
            return False, "预算耗尽后应标记为 degraded"
        if outcome.attempts != 3 or transport.calls != 3:
            return False, f"重试不封顶：attempts={outcome.attempts}, calls={transport.calls}"
        level = degrade_level(outcome)
        if level != "L3":
            return False, f"超时应映射到 L3，得到 {level}"
        return True, f"3 次超时后降级到 {level}，未超预算"
    finally:
        live.close()


# ---------------------------------------------------------------------- [4]
def gate_s4a_three_states() -> tuple[bool, str]:
    from arbiter.executor import CheckSpec, SubprocessExecutor
    from arbiter.models import Principal, Proposal
    from arbiter import Kernel, SqliteStore

    results = []
    for label, amount, executor in (
        ("成功", 500, SubprocessExecutor(CheckSpec((sys.executable, str(CHECK)), 10.0))),
        ("检查失败", 5000, SubprocessExecutor(CheckSpec((sys.executable, str(CHECK)), 10.0))),
        (
            "执行超时",
            500,
            SubprocessExecutor(
                CheckSpec((sys.executable, "-c", "import time; time.sleep(5)"), 0.3)
            ),
        ),
    ):
        with tempfile.TemporaryDirectory(prefix="arbiter-w4-") as tmp:
            store = SqliteStore(Path(tmp) / "s4a.db")
            try:
                kernel = Kernel(store, _pack())
                ada = Principal("ada")
                kernel.propose(ada, Proposal("o1", "open_account", {"account": "ada"}))
                pending = kernel.propose(
                    ada,
                    Proposal(
                        f"t_{label}",
                        "attested_deposit",
                        {"account": "ada", "amount": amount, "attested_by": "auditor"},
                    ),
                )
                if not pending.pending:
                    return False, f"{label}：预期进入 PENDING，实际 {pending}"

                verdict = kernel.run_ticket(pending.ticket_id, executor)
                results.append(f"{label}→{verdict.status}/{verdict.layer}")
                if label == "成功" and not verdict.accepted:
                    return False, f"成功路径没通过：{verdict}"
                if label != "成功" and not verdict.rejected:
                    return False, f"{label} 路径没被拦：{verdict}"
            finally:
                store.close()
    return True, "；".join(results)


def _pack():
    from packs import ledger

    return ledger


# ---------------------------------------------------------------------- [5]
def gate_regression() -> tuple[bool, str]:
    if _nested():
        return True, "跳过（嵌套运行，回归由最外层负责）"
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "ARBITER_NESTED_ACCEPTANCE": "1"}
    passed = []
    for name in ("w1_acceptance.py", "w2_acceptance.py", "w3_acceptance.py"):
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
    return True, " / ".join(passed) + " 通过"


def main() -> int:
    _setup_console()
    print("Arbiter · W4 验收门（Reasoner + S4a 执行器）")
    print("=" * 74)

    checks = [
        ("[1] 全量单测", gate_unit_suite),
        ("[2] 路径 A · 坏 JSON → 重试 → 成功", gate_retry_after_bad_json),
        ("[3] 路径 B · 连续超时 → 降级", gate_degrade_after_timeouts),
        ("[4] S4a 三态都经过 S4b", gate_s4a_three_states),
        ("[5] 回归 W1 / W2 / W3", gate_regression),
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
    print("W4 门禁：" + ("通过" if all_ok else "未通过——停下，先修"))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
