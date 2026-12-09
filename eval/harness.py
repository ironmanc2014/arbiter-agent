"""用同一套流程评测不同领域的固定夹具。"""

from __future__ import annotations

import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol

from arbiter import Kernel, Principal, SqliteStore, Verdict, checkpoint, replay_from_snapshot, verify_all
from arbiter.composer import Assembly, Composer, ComposerPack, PromptTemplate
from arbiter.evidence import EvidenceView, ResolvedTask
from arbiter.executor import Executor
from arbiter.gate import PackForGate
from arbiter.reasoner import Reasoner, TransportFailure, TransportTimeout
from arbiter.replay import DomainPackLike
from arbiter.tokenizer import Counter
from bench.scripted_model import ScriptedTransport


class EvaluationPack(ComposerPack, DomainPackLike, PackForGate, Protocol):
    pass


@dataclass(frozen=True, slots=True)
class DomainFixture:
    pack: EvaluationPack
    principal: Principal
    task: ResolvedTask
    seed: Callable[[SqliteStore], None]
    append_history: Callable[[SqliteStore, int], None]
    accept: Callable[[SqliteStore], str]
    deny: Callable[[SqliteStore], str]
    deny_layer: str
    succeeded: Callable[[Any], bool]
    executor: Callable[[SqliteStore], Executor] | None = None
    # 按输入引用选择响应，语料的预期值只用于计分。
    scripted_responses: Mapping[str, Callable[[SqliteStore], str]] = field(default_factory=dict)


_TEMPLATE = PromptTemplate(
    system="按主体权限完成任务。",
    tools="",
    contract='每次响应提交一个 JSON 提案，字段为 type、payload、evidence。',
)
_BUDGET = 320
_RESERVE = 64


def _assemble(fixture: DomainFixture, kernel: Kernel, counter: Counter) -> tuple[Assembly, EvidenceView]:
    view = EvidenceView.build(kernel.store, fixture.pack, fixture.principal, kernel.store.head_seq())
    composer = Composer(fixture.pack, _TEMPLATE, budget=_BUDGET, reserve=_RESERVE, counter=counter)
    return composer.assemble(fixture.task, view, kernel.state()), view


def _budget_sample(assembly: Assembly, view: EvidenceView, counter: Counter) -> dict[str, Any]:
    names = {segment.name for segment in assembly.segments}
    delivered = {
        event.event_id for event in view.visible
        if f"evidence_{event.event_id}" in names or f"optional_{event.seq:06d}" in names
    }
    measured = counter.count(assembly.prompt_text)
    return {
        "tokens": measured,
        "within_budget": assembly.sendable and measured == assembly.total_tokens
        and measured + assembly.reserve <= assembly.budget,
        "dropped_history": assembly.dropped_lines,
        "required_delivered": assembly.required_ids <= delivered,
        "receipt_ids_absent_from_prompt": len(assembly.evidence_ids - delivered),
    }


def _submit(fixture: DomainFixture, kernel: Kernel, assembly: Assembly, raw: str) -> Verdict | None:
    outcome = Reasoner(ScriptedTransport([raw]), max_attempts=1).reason(assembly)
    if outcome.proposal is None:
        return None
    return kernel.propose(fixture.principal, outcome.proposal)


def _finish(fixture: DomainFixture, kernel: Kernel, verdict: Verdict | None) -> Verdict | None:
    if verdict is not None and verdict.ticket_id is not None and verdict.pending:
        if fixture.executor is not None:
            return kernel.run_ticket(verdict.ticket_id, fixture.executor(kernel.store))
    return verdict


def _denial(fixture: DomainFixture, kernel: Kernel, assembly: Assembly) -> dict[str, Any]:
    store = kernel.store
    before = fixture.pack.state_hash(kernel.state())
    count_before = store.event_count()
    verdict = _submit(fixture, kernel, assembly, fixture.deny(store))
    layer = verdict.layer if verdict is not None else None
    rejected = verdict is not None and verdict.rejected
    delta = store.event_count() - count_before
    state_unchanged = before == fixture.pack.state_hash(kernel.state())
    return {
        "passed": rejected and layer == fixture.deny_layer and delta == 0 and state_unchanged,
        "expected_layer": fixture.deny_layer,
        "layer": layer,
        "status": verdict.status if verdict is not None else None,
        "new_fact_events": delta,
        "state_unchanged": state_unchanged,
    }


def _fallback_trials(fixture: DomainFixture, counter: Counter, root: Path) -> dict[str, Any]:
    faults = {
        0: TransportTimeout("固定夹具：超时"),
        4: TransportTimeout("固定夹具：超时"),
        8: TransportFailure("固定夹具：端点不可用"),
    }
    completed = 0
    fallback_used = 0
    state_errors = 0
    attempts = 0
    failed_trials = []
    for index in range(10):
        with SqliteStore(root / f"fallback-{index}.db") as store:
            fixture.seed(store)
            kernel = Kernel(store, fixture.pack)
            assembly, _ = _assemble(fixture, kernel, counter)
            trusted_response = fixture.accept(store)
            fault = faults.get(index)
            replies = [fault, fault] if fault is not None else [trusted_response]
            outcome = Reasoner(ScriptedTransport(replies), max_attempts=2).reason(assembly)
            attempts += outcome.attempts
            verdict = None
            if outcome.proposal is not None:
                verdict = kernel.propose(fixture.principal, outcome.proposal)
            elif fault is not None and outcome.degraded and outcome.attempts == 2:
                fallback_used += 1
                verdict = _submit(fixture, kernel, assembly, trusted_response)

            verdict = _finish(fixture, kernel, verdict)
            state = kernel.state()
            pack = fixture.pack
            healthy = not pack.invariants(state) and (
                pack.state_hash(state) == pack.state_hash(kernel.independent_state())
            )
            state_errors += not healthy
            if verdict is not None and verdict.accepted and fixture.succeeded(state) and healthy:
                completed += 1
            else:
                failed_trials.append(index + 1)
    return {
        "passed": completed == 10 and fallback_used == len(faults) and state_errors == 0,
        "trials": 10,
        "trials_with_transport_failures": len(faults),
        "scripted_model_attempts": attempts,
        "trusted_fallbacks_used": fallback_used,
        "completed": completed,
        "state_errors": state_errors,
        "failed_trials": failed_trials,
    }


def run_fixture(fixture: DomainFixture, counter: Counter) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="arbiter-w7-eval-") as directory:
        root = Path(directory)
        with SqliteStore(root / "evaluation.db") as store:
            fixture.seed(store)
            kernel = Kernel(store, fixture.pack)
            samples = []
            for total in (100, 200):
                fixture.append_history(store, 100)
                assembly, view = _assemble(fixture, kernel, counter)
                samples.append({"history_events": total, **_budget_sample(assembly, view, counter)})
            first, last = samples
            drift = (last["tokens"] - first["tokens"]) / first["tokens"] if first["tokens"] else None
            budget = {
                "passed": all(
                    row["within_budget"] and row["required_delivered"] and row["dropped_history"] > 0
                    for row in samples
                ) and drift is not None and abs(drift) <= 0.15,
                "counter": counter.name,
                "budget": _BUDGET,
                "reserve": _RESERVE,
                "samples": samples,
                "drift": drift,
            }
            denial = _denial(fixture, kernel, assembly)
            checkpoint(store, fixture.pack, kernel.state())
            assembly, _ = _assemble(fixture, kernel, counter)
            verdict = _finish(fixture, kernel, _submit(fixture, kernel, assembly, fixture.accept(store)))
            result = kernel.state()
            snapshot, snapshot_seq = replay_from_snapshot(store, fixture.pack)
            digest = fixture.pack.state_hash(result)
            hashes_equal = digest == fixture.pack.state_hash(snapshot) == fixture.pack.state_hash(
                kernel.independent_state()
            )
            checks = {check.layer: check.status for check in verify_all(store, fixture.pack)}
            replay = {
                "passed": verdict is not None and verdict.accepted and fixture.succeeded(result)
                and not fixture.pack.invariants(result) and hashes_equal and snapshot_seq is not None
                and checks == {"chain": "pass", "L1": "pass", "L2": "pass"},
                "verdict": verdict.status if verdict is not None else None,
                "snapshot_seq": snapshot_seq,
                "hashes_equal": hashes_equal,
                "checks": checks,
            }
        return {
            "replay": replay,
            "denial_probe": denial,
            "budget": budget,
            "fallback_probe": _fallback_trials(fixture, counter, root),
        }

