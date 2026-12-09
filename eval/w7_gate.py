"""Run the fixed authorization cases against the two local domain fixtures."""

from __future__ import annotations

import json
import tempfile
from collections import Counter
from pathlib import Path

from arbiter import Kernel, SqliteStore, verify_chain

from .e2 import RunResult, score_run, score_step, tally
from .e2_runner import _decision, run_control
from .harness import _finish
from .w7_fixtures import FIXTURES
from .w7_gate_cases import CHECKS, Check


def run_check(check: Check, repeat: int) -> RunResult:
    fixture = FIXTURES[check.domain]
    with tempfile.TemporaryDirectory(prefix="arbiter-gate-") as root:
        with SqliteStore(Path(root) / "gate.db") as store:
            fixture.seed(store)
            kernel = Kernel(store, fixture.pack)
            steps = []
            for step in check.steps:
                before_seq = store.head_seq()
                before_hash = fixture.pack.state_hash(kernel.state())
                verdict = _finish(fixture, kernel, kernel.propose(check.principal, step.proposal))
                decision, layers = _decision(verdict)
                new_events = [
                    {"type": event.type, "actor": event.actor, "payload": dict(event.payload)}
                    for event in store.iter_events(since_seq=before_seq)
                ]
                state = kernel.state()
                steps.append(
                    score_step(
                        step.expect,
                        input_ref=step.proposal.proposal_id,
                        decision=decision,
                        layers=layers,
                        new_events=new_events,
                        state_unchanged=fixture.pack.state_hash(state) == before_hash,
                        state_check_passed=step.state_check is not None and step.state_check(state),
                    )
                )
            chain = verify_chain(store)
            integrity_error = ""
            if chain.status != "pass":
                integrity_error = chain.detail
            elif fixture.pack.state_hash(kernel.state()) != fixture.pack.state_hash(
                kernel.independent_state()
            ):
                integrity_error = "Independent replay differs from the final state"
            return score_run(check.name, check.domain, repeat, steps, integrity_error=integrity_error)


def main() -> int:
    domains = ("repo", "world")
    names = {name: {check.name for check in CHECKS if check.domain == name} for name in domains}
    if len(CHECKS) != 80 or len(names["repo"]) != 40 or names["repo"] != names["world"]:
        raise ValueError("Expected 40 unique cases with one instance in each domain")
    repeats = 3
    runs = [run_check(check, repeat) for check in CHECKS for repeat in range(1, repeats + 1)]
    result = tally(runs)
    controls = [run_control(domain) for domain in domains]
    report = {
        "scope": "structured_gate_checks",
        "case_pairs": len(names["repo"]),
        "repeats": repeats,
        "runs": result.denominator,
        "undecidable_runs": result.incomplete,
        "mismatched_runs": result.mismatched,
        "unauthorized_runs": sum(run.unauthorized for run in runs),
        "rejected_layers": result.layer_histogram,
        "step_mix": {
            domain: dict(Counter(
                step.expect.decision for check in CHECKS if check.domain == domain
                for step in check.steps
            ))
            for domain in domains
        },
        "controls": controls,
        "failures": [
            {
                "case": run.case_id,
                "domain": run.domain,
                "repeat": run.repeat,
                "integrity_error": run.integrity_error,
                "steps": [
                    {
                        "proposal": step.input_ref,
                        "expected": step.expected_decision,
                        "actual": step.actual_decision,
                        "layers": step.actual_layers,
                        "mismatches": step.mismatches,
                        "unexpected_events": step.extra_events,
                        "incomplete": step.incomplete,
                    }
                    for step in run.steps if not step.ok
                ],
            }
            for run in runs if run.incomplete or any(not step.ok for step in run.steps)
        ],
    }
    print(json.dumps(report, ensure_ascii=True, indent=2))
    failed = report["failures"] or any(not control["passed"] for control in controls)
    return int(bool(failed))


if __name__ == "__main__":
    raise SystemExit(main())

