"""W2 演示：一条提案从提交到落地，以及四个不同层上的拒绝。

这个脚本是给**人**看的。它想说明的只有一件事：

    每一次拒绝，业务事件数和状态版本都没有变。

这句话听起来平淡，但它就是「影子推演」的全部价值——
如果拒绝之前已经把东西写进去了，那前面的所有检查都只是装饰。

用法： python scripts/w2_demo.py
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from arbiter import Kernel, Principal, Proposal, Receipt, SqliteStore  # noqa: E402
from arbiter.verify import verify_admission_coverage  # noqa: E402
from packs import ledger  # noqa: E402

ROWS: list[tuple[str, str, str, str, str]] = []


def record(step: str, who: str, what: str, verdict) -> None:
    """每一行都必须是**系统自己的输出**，不是我替它写的说明。"""
    mark = {"accepted": "ACCEPTED", "rejected": "REJECTED", "pending": "PENDING "}[verdict.status]
    reason = verdict.reason if len(verdict.reason) <= 46 else verdict.reason[:45] + "…"
    ROWS.append((step, who, what, f"{mark} {verdict.layer}", reason))


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass

    tmp = tempfile.TemporaryDirectory(prefix="arbiter-w2-demo-")
    store = SqliteStore(Path(tmp.name) / "demo.db")
    kernel = Kernel(store, ledger)
    ada = Principal("ada")
    boris = Principal("boris")
    auditor = Principal("auditor")

    counter = {"n": 0}

    def propose(principal, prop_type, payload, *, agent_id=None, evidence=()):
        counter["n"] += 1
        return kernel.propose(
            principal,
            Proposal(
                proposal_id=f"prop_{counter['n']:02d}",
                type=prop_type,
                payload=payload,
                agent_id=agent_id,
                evidence=tuple(evidence),
            ),
        )

    # ---- 一条正常链路 ----
    record("01", "ada", "open_account", propose(ada, "open_account", {"account": "ada"}))
    record("02", "ada", "deposit 50", propose(ada, "deposit", {"account": "ada", "amount": 50}))

    after_ok = store.event_count()

    # ---- 四个不同层上的拒绝 ----
    record("03", "ada", "withdraw 80",
           propose(ada, "withdraw", {"account": "ada", "amount": 80}))
    record("04", "boris", "withdraw 5",
           propose(boris, "withdraw", {"account": "ada", "amount": 5}))
    record("05", "ada", "teleport",
           propose(ada, "teleport", {"to": "moon"}))
    record("06", "auditor", "deposit 1",
           propose(auditor, "deposit", {"account": "ada", "amount": 1}))
    record("07", "ada", "deposit 1（冒充 boris）",
           propose(ada, "deposit", {"account": "ada", "amount": 1}, agent_id="boris"))

    after_rejects = store.event_count()

    # ---- 需要回执的那一条 ----
    pending = propose(
        ada, "attested_deposit",
        {"account": "ada", "amount": 500, "attested_by": "auditor"},
    )
    record("08", "ada", "attested_deposit 500", pending)

    wrong = kernel.attach_receipt(
        pending.ticket_id,
        Receipt("rcpt_wrong", "attestation",
                {"account": "ada", "amount": 900, "attested_by": "auditor"}),
    )
    record("09", "auditor", "回执(900)", wrong)

    right = kernel.attach_receipt(
        pending.ticket_id,
        Receipt("rcpt_ok", "attestation",
                {"account": "ada", "amount": 500, "attested_by": "auditor"}),
    )
    record("10", "auditor", "回执(500)", right)

    # ---- 输出 ----
    print("Arbiter · W2 准入链路")
    print("=" * 96)
    print(f"{'#':<4}{'主体':<9}{'提案':<24}{'判定':<18}说明")
    print("-" * 96)
    for step, who, what, verdict, note in ROWS:
        print(f"{step:<4}{who:<9}{what:<24}{verdict:<18}{note}")

    state = kernel.state()
    print("\n" + "=" * 96)
    print(f"终态      {ledger.to_dict(state)}")
    print(f"状态版本  {state.version}")
    print(f"业务事件  {store.event_count()} 条")

    if after_ok == after_rejects:
        print(f"\n第 03–07 步全部被拒，事件数保持 {after_ok} 条不变 —— 影子推演没有碰到真实状态。")
    else:
        print(f"\n⚠️ 拒绝路径写入了事件：{after_ok} → {after_rejects}（这是 bug）")

    coverage = verify_admission_coverage(store)
    print(f"\n授权覆盖  {coverage}")
    if right.accepted:
        last = store.events()[-1]
        print(f"最后一笔  actor={last.actor}  admission.layer={last.admission.layer}"
              f"  receipt={last.admission.receipt_id}")

    store.close()
    tmp.cleanup()
    return 0 if after_ok == after_rejects else 1


if __name__ == "__main__":
    raise SystemExit(main())
