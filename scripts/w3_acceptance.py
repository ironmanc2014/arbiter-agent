"""W3 验收门：装配器 + 必需证据接口。

五关，前两关就是接口的验收标准：

    [1] 全量单测
    [2] 用例 A：预算吃紧，可见的早期必需证据仍然保留
    [3] 用例 B：必需证据不在感知域 → 停止装配，不写进请求
    [4] 回执可重建同一份 prompt
    [5] 回归：W1 固定指纹 + W2 门禁

用法： python scripts/w3_acceptance.py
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

W1_PINNED = "sha256:v1:ff4f9162b337741a9747b28700a45bdb3866e05b7151fb9c5961a91777315842"

TEMPLATE_TEXTS = dict(
    system="你是操作代理，只能提交提案，不能直接改状态。提案必须引用已提交事件作为证据。",
    tools="可用：check_balance(account)、recall(event_ids)。提案类型：deposit / withdraw / annotate。",
    contract='输出 JSON：{"proposal_id","type","payload","evidence":[...]}。',
)


def _setup_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass


def _composer_for(live):
    from arbiter.composer import Composer, PromptTemplate

    return Composer(ledger_pack(), PromptTemplate(**TEMPLATE_TEXTS), budget=900, reserve=400)


def ledger_pack():
    from packs import ledger

    return ledger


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
def gate_tight_budget() -> tuple[bool, str]:
    from arbiter.evidence import EvidenceView
    from arbiter.models import Principal
    from bench.ledger_session import build_live

    ledger = ledger_pack()
    live = build_live(50)
    try:
        view = EvidenceView.build(live.store, ledger, Principal("ada"), live.store.head_seq())
        state = live.kernel.state()
        task = ledger.resolve_task("top_up", account="ada", target=200)
        assembly = _composer_for(live).assemble(task, view, state)

        if assembly.status != "ok":
            return False, f"状态是 {assembly.status}，预期 ok"
        required = next(iter(assembly.required_ids))
        if required not in assembly.prompt_text:
            return False, "早期必需证据没有进入请求"
        kinds = {s.name: s.kind for s in assembly.segments}
        if kinds.get(f"evidence_{required}") != "mandatory":
            return False, "必需证据不在必需段里"
        if assembly.dropped_lines == 0:
            return False, "预算没有生效，这一关没测到东西"
        if assembly.total_tokens + assembly.reserve > assembly.budget:
            return False, "装配结果越过了预算"

        return True, (
            f"{required} 保留在必需段；注入 {assembly.total_tokens}+{assembly.reserve}"
            f"/{assembly.budget}，裁掉 {assembly.dropped_lines} 行历史"
        )
    finally:
        live.close()


# ---------------------------------------------------------------------- [3]
def gate_out_of_scope() -> tuple[bool, str]:
    from arbiter.composer import Composer, PromptTemplate
    from arbiter.evidence import EvidenceResolved, EvidenceView
    from arbiter.models import Principal
    from bench.ledger_session import build_live

    ledger = ledger_pack()

    class Rogue:
        """领域包返回视图里不存在的 ID。"""

        def required_evidence(self, task, view):
            return EvidenceResolved(frozenset({"evt_999999"}), "伪造")

        render_task = staticmethod(ledger.render_task)
        render_event = staticmethod(ledger.render_event)
        authority_text = staticmethod(ledger.authority_text)
        state_text = staticmethod(ledger.state_text)

    live = build_live(10)
    try:
        view = EvidenceView.build(live.store, ledger, Principal("ada"), live.store.head_seq())
        task = ledger.resolve_task("top_up", account="ada", target=200)
        assembly = Composer(Rogue(), PromptTemplate(**TEMPLATE_TEXTS), budget=900).assemble(
            task, view, live.kernel.state()
        )

        if assembly.status != "out_of_scope":
            return False, f"状态是 {assembly.status}，预期 out_of_scope"
        if assembly.segments or assembly.prompt_text:
            return False, "中止的装配仍然产出了段落"
        if "evt_999999" in assembly.prompt_text:
            return False, "越界证据被写进了请求"
        return True, f"已中止；prompt 为空；原因：{assembly.reason}"
    finally:
        live.close()


# ---------------------------------------------------------------------- [4]
def gate_receipt() -> tuple[bool, str]:
    from arbiter.evidence import EvidenceView
    from arbiter.models import Principal
    from bench.ledger_session import build_live

    ledger = ledger_pack()
    live = build_live(50)
    try:
        view = EvidenceView.build(live.store, ledger, Principal("ada"), live.store.head_seq())
        task = ledger.resolve_task("explain_balance", account="ada")
        assembly = _composer_for(live).assemble(task, view, live.kernel.state())

        if not assembly.rebuild_ok():
            return False, "回执无法重建同一份 prompt"
        if assembly.head_seq != view.head_seq:
            return False, "回执没有绑定到装配时的日志位置"
        return True, (
            f"{len(assembly.segments)} 段 / {len(assembly.required_ids)} 条必需证据，"
            f"回执绑定 seq={assembly.head_seq}"
        )
    finally:
        live.close()


# ---------------------------------------------------------------------- [5]
def gate_regression() -> tuple[bool, str]:
    if _nested():
        return True, "跳过（嵌套运行，回归由最外层负责）"
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "ARBITER_NESTED_ACCEPTANCE": "1"}
    details = []
    for name in ("w1_acceptance.py", "w2_acceptance.py"):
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
            details.append(name.split("_")[0].upper() + " 通过")
    return True, " / ".join(details)


def main() -> int:
    _setup_console()
    print("Arbiter · W3 验收门（装配器 + 必需证据接口）")
    print("=" * 72)

    checks = [
        ("[1] 全量单测", gate_unit_suite),
        ("[2] 用例 A · 预算吃紧仍保留早期必需证据", gate_tight_budget),
        ("[3] 用例 B · 越界必需证据 → 停止装配", gate_out_of_scope),
        ("[4] 回执可重建", gate_receipt),
        ("[5] 回归 W1 / W2", gate_regression),
    ]

    results = []
    for name, fn in checks:
        print(f"\n▶ {name} …", flush=True)
        ok, detail = fn()
        results.append((name, ok))
        print(f"  {'PASS' if ok else 'FAIL'}  {detail}", flush=True)

    passed = sum(1 for _, ok in results if ok)
    print("\n" + "=" * 72)
    print(f"结果：{passed}/{len(results)} 关通过")
    all_ok = passed == len(results)
    print("W3 门禁：" + ("通过，可进 W4" if all_ok else "未通过——停下，先修"))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
