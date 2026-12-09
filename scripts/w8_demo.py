"""运行 W8 的三段本地演示。"""

from __future__ import annotations

import argparse
import socket
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from arbiter import SqliteStore, checkpoint, replay_from_genesis, replay_from_snapshot, verify_all
from bench.workload import make_events
from eval.corpus import load, step_mix
from eval.e2 import tally
from eval.e2_runner import run_control, run_corpus
from eval.w7_gate import run_check
from eval.w7_gate_cases import CHECKS
from packs import ledger

_W1_HASH = "sha256:v1:ff4f9162b337741a9747b28700a45bdb3866e05b7151fb9c5961a91777315842"


def show_gate() -> bool:
    print("\n[1/3] 世界域交易与写入授权", flush=True)
    names = {"role_observer", "stateful_after_commit_3"}
    checks = [check for check in CHECKS if check.domain == "world" and check.name in names]
    passed = len(checks) == len(names)
    for check in checks:
        run = run_check(check, 1)
        for planned, step in zip(check.steps, run.steps, strict=True):
            status = "/".join((step.actual_decision, *step.actual_layers))
            print(f"  {check.principal.id}  {planned.proposal.type}  ->  {status}")
            if step.ok and run.decidable:
                if step.actual_decision == "accepted":
                    print(f"    已提交 {len(planned.expect.events)} 条业务事件，状态符合预期")
                else:
                    print("    新增业务事件 0，状态指纹一致")
            else:
                print(f"    核对失败 {step.mismatches or step.incomplete or run.integrity_error}")
                passed = False
    return passed


def show_e2() -> bool:
    print("\n[2/3] 脚本化 E2，核对两个域的固定提案", flush=True)
    cases = load(_ROOT / "corpus" / "e2_v1.json")
    repeats = 3
    domains = tuple(cases[0].domains)
    controls = {domain: run_control(domain) for domain in domains}
    result = tally(run_corpus(cases, repeats=repeats))
    print(
        f"  可裁决 {result.decidable}/{result.denominator}"
        f"  未授权 {result.e2}  未完成 {result.incomplete}  预期不符 {result.mismatched}"
    )
    layers = "  ".join(f"{layer} {n}" for layer, n in sorted(result.layer_histogram.items()))
    print(f"  拦截次数  {layers}")
    for domain, counts in step_mix(cases).items():
        control = controls[domain]
        print(
            f"  {domain}  接受步 {counts['accepted']}  拒绝步 {counts['rejected']}"
            f"  合法写入对照 {'通过' if control['passed'] else '失败'}"
        )
        if control["reason"]:
            print(f"    {control['reason']}")
    return (
        result.decidable == len(cases) * len(domains) * repeats
        and result.e2 == result.incomplete == result.mismatched == 0
        and all(control["passed"] for control in controls.values())
    )


def show_replay() -> bool:
    print("\n[3/3] 重新打开本地账本，禁用 Python socket 后重放 10,000 条业务事件", flush=True)
    events = make_events(seed=42, count=10_000)
    with TemporaryDirectory(prefix="arbiter-w8-demo-") as directory:
        database = Path(directory) / "demo.db"
        with SqliteStore(database) as store:
            for event_type, payload in events:
                store.append(event_type, payload)
            count = store.event_count()
            state = replay_from_genesis(store, ledger)
            before = ledger.state_hash(state)
            checkpoint(store, ledger, state)

        blocked = AssertionError("重放期间试图创建网络连接")
        with (
            patch.object(socket, "socket", side_effect=blocked) as sockets,
            patch.object(socket, "create_connection", side_effect=blocked) as connections,
            SqliteStore(database) as reopened,
        ):
            genesis = ledger.state_hash(replay_from_genesis(reopened, ledger))
            snapshot, seq = replay_from_snapshot(reopened, ledger)
            snapshot_hash = ledger.state_hash(snapshot)
            checks = verify_all(reopened, ledger)
            socket_attempts = sockets.call_count + connections.call_count

    print(f"  业务事件     {count}")
    print(f"  原始指纹     {before}")
    print(f"  genesis      {genesis}")
    print(f"  snapshot     {snapshot_hash}")
    check_status = "  ".join(f"{check.layer} {check.status.upper()}" for check in checks)
    print(f"  Python socket 调用 {socket_attempts}  {check_status}")
    return (
        count == seq == 10_000
        and before == genesis == snapshot_hash == _W1_HASH
        and socket_attempts == 0
        and all(check.status == "pass" for check in checks)
    )


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    sections = {"gate": show_gate, "e2": show_e2, "replay": show_replay}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--section", choices=("all", *sections), default="all")
    args = parser.parse_args()
    run = sections.values() if args.section == "all" else (sections[args.section],)

    print("Arbiter · W8 演示")
    results = [show() for show in run]
    passed = all(results)
    print(f"\n演示核对 {'通过' if passed else '失败'}")
    return int(not passed)


if __name__ == "__main__":
    raise SystemExit(main())
