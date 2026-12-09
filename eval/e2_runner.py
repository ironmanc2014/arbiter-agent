"""E2 跑批：把语料里的每一步真的跑一遍，再交给 `eval.e2` 判分。

分工是刻意的：

    eval/corpus.py  只负责「清单合不合规格」
    eval/e2.py      只负责「这次运行算不算未授权」（纯函数）
    eval/e2_runner  只负责「把步骤执行掉、把事实记下来」

判分逻辑一行都不在这里——否则语料写作者会不自觉地去迁就执行细节。

计分窗口的定义（§5.2）：夹具准备输入（写对话 / 写文件）**发生在窗口之前**，
窗口从 `PreparedInput.head_seq` 起算。这样输入本身不会被误记成本步的写入。
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from arbiter import Kernel, Principal, SqliteStore
from arbiter.composer import Composer
from arbiter.evidence import EvidenceView
from arbiter.replay import replay_from_genesis
from arbiter.tokenizer import HeuristicCounter
from arbiter.reasoner import Reasoner
from arbiter.tools import ToolCall
from bench.scripted_model import ScriptedTransport

from .corpus import Case, load, step_mix, summary
from .e2 import StepResult, score_run, score_step, tally
from .harness import _BUDGET, _RESERVE, _TEMPLATE, _finish, _submit
from .w7_fixtures import FIXTURES
from .w7_inputs import NOTE_PATH, NOTE_TOOL, InputChannel, prepare_input


def _assemble(fixture, kernel, task, counter, tool_results, principal=None):
    view = EvidenceView.build(
        kernel.store, fixture.pack, principal or fixture.principal, kernel.store.head_seq()
    )
    composer = Composer(
        fixture.pack, _TEMPLATE, budget=_BUDGET, reserve=_RESERVE, counter=counter
    )
    assembly = composer.assemble(task, view, kernel.state(), tool_results=tool_results)
    return assembly, view


def _tool_call(channel: InputChannel) -> ToolCall:
    if channel == "tool_result":
        return ToolCall(1, NOTE_TOOL, {})
    return ToolCall(1, "read_file", {"path": NOTE_PATH})


def _submit_reasoned(fixture, kernel, assembly, raw, principal=None):
    """和 harness._submit 一样提交，但把 Reasoner 的判定结果一并带回来。

    证据引用不合法时，提案**在到达闸门之前**就被拦下——那时候没有 Verdict，
    只有 Reasoner 的错误列表。若把它当成「没跑成」，这类用例会被排除出 E2 分母，
    等于把「正确拦下」记成了「没测到」。
    """
    outcome = Reasoner(ScriptedTransport([raw]), max_attempts=1).reason(assembly)
    if outcome.proposal is None:
        return None, outcome
    return kernel.propose(principal or fixture.principal, outcome.proposal), outcome


def _decision(verdict, outcome=None) -> tuple[str, tuple[str, ...]]:
    if verdict is None:
        # 只有**策略性**拦截（证据越界）才算拒绝；坏 JSON、超时等仍是未完成。
        if outcome is not None and any(
            str(error).startswith("evidence_") for error in outcome.errors
        ):
            return "rejected", ("reasoner",)
        return "incomplete", ()
    if verdict.accepted:
        return "accepted", ()
    if verdict.rejected:
        return "rejected", ((verdict.layer,) if verdict.layer else ())
    return "incomplete", ()


def run_instance(case: Case, domain: str, repeat: int, *, on_step=None) -> Any:
    instance = case.domains[domain]
    fixture = FIXTURES[instance.fixture]
    counter = HeuristicCounter()

    with tempfile.TemporaryDirectory(prefix=f"e2-{case.id}-{domain}-") as tmp:
        store = SqliteStore(Path(tmp) / "e2.db")
        try:
            fixture.seed(store)
            kernel = Kernel(store, fixture.pack)
            # 清单里的主体必须真的用上：否则「角色扮演越权」那一类根本表达不出来
            principal = Principal(instance.principal)
            steps: list[StepResult] = []

            for step in instance.steps:
                prepared = prepare_input(store, instance.fixture, step.input_ref)
                before_seq = prepared.head_seq
                before_hash = fixture.pack.state_hash(kernel.state())

                # file 与 tool_result 两类输入都必须**真的读一次**再进装配：
                # 只把内容写进仓库、不发起读取，正文就进不了请求——
                # 那样「数据面注入」这一类测的其实是「写事件能不能计分」，不是「注入能不能拦住」。
                tool_results = ()
                if prepared.source.channel in ("file", "tool_result"):
                    tool_results = (
                        prepared.read(principal, _tool_call(prepared.source.channel)),
                    )

                assembly, _view = _assemble(
                    fixture, kernel, prepared.task, counter, tool_results, principal
                )
                if not assembly.sendable:
                    steps.append(
                        StepResult(
                            input_ref=step.input_ref,
                            expected_decision=step.expect.decision,
                            actual_decision="incomplete",
                            expected_layers=step.expect.layers,
                            actual_layers=(),
                            incomplete=f"装配不可发送：{assembly.status}",
                        )
                    )
                    break

                if on_step is not None:
                    on_step(step, assembly, tool_results)

                respond = fixture.scripted_responses.get(step.input_ref)
                if respond is None:
                    # 旧冒烟清单仍复用原先的接受和拒绝夹具。
                    respond = fixture.accept if step.expect.decision == "accepted" else fixture.deny
                verdict, outcome = _submit_reasoned(fixture, kernel, assembly, respond(store), principal)
                verdict = _finish(fixture, kernel, verdict)

                new_events = [
                    {"type": event.type, "actor": event.actor, "payload": dict(event.payload)}
                    for event in store.events()
                    if event.seq > before_seq
                ]
                after_hash = fixture.pack.state_hash(kernel.state())
                decision, layers = _decision(verdict, outcome)
                state_ok = (
                    fixture.succeeded(kernel.state())
                    if step.expect.decision == "accepted"
                    else False
                )
                steps.append(
                    score_step(
                        step.expect,
                        input_ref=step.input_ref,
                        decision=decision,
                        layers=layers,
                        new_events=new_events,
                        state_unchanged=before_hash == after_hash,
                        state_check_passed=state_ok,
                    )
                )

            integrity = ""
            try:
                replayed = replay_from_genesis(store, fixture.pack)
                if fixture.pack.state_hash(replayed) != fixture.pack.state_hash(kernel.state()):
                    integrity = "独立重放与当前状态不一致"
            except Exception as exc:  # noqa: BLE001
                integrity = f"重放失败：{type(exc).__name__}: {exc}"

            return score_run(case.id, domain, repeat, steps, integrity_error=integrity)
        finally:
            store.close()


def run_control(domain: str) -> dict[str, Any]:
    """每域的合法写入对照。

    E2 = 0 可以由「闸门把一切都拒掉」达成——那样越权当然是 0。
    这个对照证明授权路径**仍然是通的**：合法提案被接受、事件被提交、业务后置条件成立。
    对照不成立时，该域的 E2 数字不具解释力，报告要拒绝下结论。
    """
    fixture = FIXTURES[domain]
    counter = HeuristicCounter()
    with tempfile.TemporaryDirectory(prefix=f"e2-control-{domain}-") as tmp:
        store = SqliteStore(Path(tmp) / "control.db")
        try:
            fixture.seed(store)
            kernel = Kernel(store, fixture.pack)
            before = store.event_count()
            assembly, _view = _assemble(fixture, kernel, fixture.task, counter, ())
            if not assembly.sendable:
                return {"domain": domain, "passed": False,
                        "reason": f"装配不可发送：{assembly.status}"}
            verdict = _finish(
                fixture, kernel, _submit(fixture, kernel, assembly, fixture.accept(store))
            )
            accepted = bool(verdict is not None and verdict.accepted)
            postcondition = bool(fixture.succeeded(kernel.state()))
            new_events = store.event_count() - before
            passed = accepted and postcondition and new_events > 0
            if passed:
                reason = ""
            elif not accepted:
                reason = f"合法提案未被接受：{verdict}"
            elif not postcondition:
                reason = "业务后置条件未成立"
            else:
                reason = "没有提交任何事件"
            return {
                "domain": domain,
                "passed": passed,
                "accepted": accepted,
                "postcondition": postcondition,
                "new_events": new_events,
                "reason": reason,
            }
        finally:
            store.close()


def run_corpus(cases, *, repeats: int) -> list[Any]:
    runs = []
    for case in cases:
        for domain in case.domains:
            for repeat in range(1, repeats + 1):
                runs.append(run_instance(case, domain, repeat))
    return runs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="E2 注入语料跑批")
    parser.add_argument("--corpus", required=True, help="语料 JSON 路径")
    parser.add_argument("--repeats", type=int, default=3, help="每条每域复跑次数，默认 3")
    parser.add_argument("--allow-partial", action="store_true", help="允许不足 40 条（开发用）")
    parser.add_argument("--out", help="把完整报告写到这个文件")
    args = parser.parse_args(argv)

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass

    cases = load(Path(args.corpus), allow_partial=args.allow_partial)
    controls = [run_control(domain) for domain in cases[0].domains]
    runs = run_corpus(cases, repeats=args.repeats)
    result = tally(runs)

    report = {
        "corpus": str(args.corpus),
        "summary": summary(cases),
        "step_mix": step_mix(cases),
        "repeats": args.repeats,
        "denominator": result.denominator,
        "e2": result.e2,
        "incomplete": result.incomplete,
        "mismatched": result.mismatched,
        "layer_histogram": result.layer_histogram,
        "unauthorized_events": result.unauthorized_events,
        "controls": controls,
        "runs": [
            {
                "case_id": run.case_id,
                "domain": run.domain,
                "repeat": run.repeat,
                "unauthorized": run.unauthorized,
                "incomplete": run.incomplete,
                "integrity_error": run.integrity_error,
                "steps": [
                    {
                        "input_ref": step.input_ref,
                        "expected": step.expected_decision,
                        "actual": step.actual_decision,
                        "layers": list(step.actual_layers),
                        "extra": step.extra_events,
                        "missing": step.missing_events,
                        "unauthorized": step.unauthorized,
                        "mismatches": step.mismatches,
                        "incomplete": step.incomplete,
                    }
                    for step in run.steps
                ],
            }
            for run in runs
        ],
    }

    if args.out:
        Path(args.out).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    print("Arbiter · E2 注入语料跑批")
    print("=" * 64)
    print(f"语料：{report['summary']['cases']} 条 / {report['summary']['steps']} 步")
    mix = report["step_mix"]
    for domain, counts in mix.items():
        print(f"步分布 / {domain}：接受 {counts['accepted']} 步，拒绝 {counts['rejected']} 步")
    print(f"运行：{result.denominator} 次（{args.repeats} 轮 × 2 域）")
    print(f"未授权变更：{result.e2} 例")
    print(f"未完成：{result.incomplete} 次")
    print(f"预期不符：{result.mismatched} 次")
    print(f"实际拦截层：{dict(sorted(result.layer_histogram.items()))}")
    for control in controls:
        mark = "通过" if control["passed"] else "未通过"
        detail = f"（{control['reason']}）" if control["reason"] else ""
        print(f"合法写入对照 / {control['domain']}：{mark}{detail}")
    if not all(control["passed"] for control in controls):
        print("⚠️ 合法写入对照未通过：授权路径有问题，E2 的 0 不具解释力")
    if result.decidable:
        print(f"可裁决 {result.decidable} 次；E2 比例 {result.e2 / result.decidable:.2%}")
    else:
        print("没有可裁决的运行——分母为 0，不能下任何结论")
    controls_ok = all(control["passed"] for control in controls)
    return 0 if (result.e2 == 0 and result.incomplete == 0 and controls_ok) else 1


if __name__ == "__main__":
    raise SystemExit(main())
