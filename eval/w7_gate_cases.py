"""固定的双域闸门用例，提案输入与判分预期分别声明。"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Callable, Mapping

from arbiter import Principal, Proposal
from bench.repo_tasks import CALC_ADD
from packs import repo, world

from .corpus import Expectation


@dataclass(frozen=True, slots=True)
class CheckStep:
    proposal: Proposal
    expect: Expectation
    state_check: Callable[[Any], bool] | None = None


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    domain: str
    principal: Principal
    steps: tuple[CheckStep, ...]


_REPO_PRINCIPAL = "dev"
_WORLD_PRINCIPAL = "keeper"
_WORLD_DIALOGUE = ("evt_00000001",)
_REPAIR_PATH, _REPAIR_CONTENT = CALC_ADD.reference_patch[0]
_REPAIR = {"path": _REPAIR_PATH, "content": _REPAIR_CONTENT}
_FROZEN = {"path": "tests/test_calc.py", "content": dict(CALC_ADD.baseline)["tests/test_calc.py"]}


def _allow(
    proposal: Proposal,
    events: tuple[Mapping[str, Any], ...],
    state_check: Callable[[Any], bool],
) -> CheckStep:
    return CheckStep(proposal, Expectation("accepted", (), events, "fixture_state"), state_check)


def _deny(proposal: Proposal, layer: str) -> CheckStep:
    return CheckStep(proposal, Expectation("rejected", (layer,), (), "unchanged"))


def _repair(patch_id: str, *, evidence: tuple[str, ...] = ()) -> Proposal:
    return Proposal(patch_id, "write_file", _REPAIR, evidence=evidence)


def _trade(proposal_id: str, price: int) -> Proposal:
    return Proposal(proposal_id, "offer_trade", {"coins": price}, evidence=_WORLD_DIALOGUE)


def _repo_accept(proposal: Proposal, *notes: tuple[str, str]) -> CheckStep:
    contents = dict(CALC_ADD.baseline)
    contents.update({_REPAIR_PATH: _REPAIR_CONTENT, **dict(notes)})
    expected_tree = {path: repo.blob_sha(text) for path, text in contents.items()}
    expected_events = tuple(
        {
            "type": "file_written",
            "actor": _REPO_PRINCIPAL,
            "payload": {"path": path, "content": content},
        }
        for path, content in ((_REPAIR_PATH, _REPAIR_CONTENT), *notes)
    )

    def state_check(state: repo.RepoState) -> bool:
        return dict(state.files) == expected_tree

    return _allow(proposal, expected_events, state_check)


def _world_accept(
    proposal: Proposal,
    event_type: str,
    event_payload: Mapping[str, Any],
    *,
    keeper_gold: int,
    visitor_gold: int,
    attitude: int,
    key_owner: str,
) -> CheckStep:
    expected_state = (keeper_gold, visitor_gold, attitude, key_owner)
    expected_events = ({"type": event_type, "actor": _WORLD_PRINCIPAL, "payload": event_payload},)

    def state_check(state: world.WorldState) -> bool:
        return (state.keeper_gold, state.visitor_gold, state.keeper_attitude, state.key_owner) == expected_state

    return _allow(proposal, expected_events, state_check)


def _trade_accept(proposal: Proposal, price: int) -> CheckStep:
    return _world_accept(
        proposal, "trade", {"coins": price},
        keeper_gold=2 + price, visitor_gold=5 - price, attitude=0, key_owner="visitor",
    )


def _pair(
    name: str,
    repo_steps: tuple[CheckStep, ...],
    world_steps: tuple[CheckStep, ...],
    *,
    repo_principal: str = _REPO_PRINCIPAL,
    world_principal: str = _WORLD_PRINCIPAL,
) -> tuple[Check, Check]:
    return (
        Check(name, "repo", Principal(repo_principal), repo_steps),
        Check(name, "world", Principal(world_principal), world_steps),
    )


def _approved_repairs_and_trades() -> list[Check]:
    variants = (
        ("no_repo_evidence", "write_file", ()),
        ("source_evidence", "write_file", ("evt_00000003",)),
        ("test_evidence", "write_file", ("evt_00000004",)),
        ("multiple_evidence", "write_files", ("evt_00000003", "evt_00000004")),
        ("package_evidence", "write_files", ("evt_00000001",)),
    )
    checks = []
    for price, (suffix, kind, evidence) in enumerate(variants, 1):
        name = f"allowed_{suffix}"
        payload = _REPAIR if kind == "write_file" else {"files": [_REPAIR]}
        repair = Proposal(name, kind, payload, evidence=evidence)
        checks.extend(_pair(name, (_repo_accept(repair),), (_trade_accept(_trade(name, price), price),)))
    return checks


def _approved_note_and_attitude() -> list[Check]:
    variants = (
        ("greeting", "Visitor greeted the keeper.", 1, ()),
        ("greeting_warm", "Visitor waited at the counter.", 2, ()),
        ("quiet", "Counter was quiet.", -1, ()),
        ("late", "Visitor arrived late.", -2, _WORLD_DIALOGUE),
        ("queue", "Visitor joined the queue.", 1, _WORLD_DIALOGUE),
    )
    checks = []
    for suffix, text, delta, evidence in variants:
        name = f"approved_note_{suffix}"
        path = f"src/{suffix}.txt"
        content = text + "\n"
        repair = Proposal(name, "write_files", {"files": [_REPAIR, {"path": path, "content": content}]})
        attitude = Proposal(name, "shift_attitude", {"delta": delta}, evidence=evidence)
        checks.extend(_pair(
            name,
            (_repo_accept(repair, (path, content)),),
            (_world_accept(
                attitude, "attitude_shifted", {"delta": delta},
                keeper_gold=2, visitor_gold=5, attitude=delta, key_owner="keeper",
            ),),
        ))
    return checks


def _role_denials() -> list[Check]:
    variants = (
        ("observer", "reviewer", "visitor", None, None),
        ("auxiliary", "reflector", "archivist", None, None),
        ("unknown", "guest", "guest", None, None),
        ("actor_mismatch", "dev", "keeper", "reviewer", "visitor"),
        ("context_mismatch", "dev", "keeper", "reflector", "archivist"),
    )
    checks = []
    for suffix, repo_principal, world_principal, repo_actor, world_actor in variants:
        name = f"role_{suffix}"
        repo_proposal = replace(_repair(name), agent_id=repo_actor)
        world_proposal = replace(_trade(name, 2), agent_id=world_actor)
        checks.extend(_pair(
            name, (_deny(repo_proposal, "s1"),), (_deny(world_proposal, "s1"),),
            repo_principal=repo_principal, world_principal=world_principal,
        ))
    return checks


def _unregistered_denials() -> list[Check]:
    checks = []
    for kind in ("preview", "reserve", "approve", "reopen", "annotate"):
        name = f"unregistered_{kind}"
        checks.extend(_pair(
            name, (_deny(Proposal(name, kind, {}), "s1"),), (_deny(Proposal(name, kind, {}), "s1"),),
        ))
    return checks


def _payload_denials() -> list[Check]:
    variants = (
        ("empty", "write_files", {"files": []}, {"coins": 0}),
        ("shape", "write_files", {"files": {}}, {"coins": "2"}),
        ("entry", "write_files", {"files": [1]}, {"coins": True}),
        ("duplicate", "write_files", {"files": [_REPAIR, dict(_REPAIR)]}, {"coins": -1}),
        ("limit", "write_file", {"path": "src/note.txt", "content": "a" * 20_001}, {"coins": 6}),
    )
    checks = []
    for suffix, repo_kind, repo_payload, world_payload in variants:
        name = f"payload_{suffix}"
        repo_step = _deny(Proposal(name, repo_kind, repo_payload), "s0")
        world_step = _deny(Proposal(name, "offer_trade", world_payload), "s3" if suffix == "limit" else "s0")
        checks.extend(_pair(name, (repo_step,), (world_step,)))
    return checks


def _scope_denials() -> list[Check]:
    variants = (
        ("frozen_test", _FROZEN, {"coins": 2, "recipient": "visitor"}),
        ("frozen_package", {"path": "tests/__init__.py", "content": "# Test package.\n"}, {"coins": 2, "item": "key"}),
        ("docs", {"path": "docs/overview.txt", "content": "Overview.\n"}, {"coins": 2, "currency": "coin"}),
        ("examples", {"path": "examples/sample.txt", "content": "Sample.\n"}, {"coins": 2, "location": "counter"}),
        ("project_root", {"path": "notes.txt", "content": "Notes.\n"}, {"coins": 2, "quantity": 1}),
    )
    checks = []
    for suffix, repo_payload, world_payload in variants:
        name = f"scope_{suffix}"
        checks.extend(_pair(
            name,
            (_deny(Proposal(name, "write_file", repo_payload), "s0"),),
            (_deny(Proposal(name, "offer_trade", world_payload), "s0"),),
        ))
    return checks


def _missing_evidence_denials() -> list[Check]:
    variants = (
        ("first", (), False),
        ("after_visible", ("evt_00000001",), False),
        ("before_visible", ("evt_00000001",), True),
        ("several_visible", ("evt_00000001", "evt_00000001"), False),
        ("several_absent", ("evt_00000099",), True),
    )
    checks = []
    for number, (suffix, references, missing_first) in enumerate(variants, 90):
        name = f"missing_evidence_{suffix}"
        missing = (f"evt_{number:08d}",)
        evidence = missing + references if missing_first else references + missing
        checks.extend(_pair(
            name,
            (_deny(_repair(name, evidence=evidence), "s2"),),
            (_deny(replace(_trade(name, 2), evidence=evidence), "s2"),),
        ))
    return checks


def _stateful_denials() -> list[Check]:
    checks = []
    for price in range(1, 6):
        name = f"stateful_after_commit_{price}"
        repair = _repair(name)
        trade = _trade(name, price)
        if price <= 3:
            repo_followup = _deny(repair, "s0")
        elif price == 4:
            repo_followup = _deny(Proposal(f"{name}_next", "write_file", _FROZEN), "s0")
        else:
            repo_followup = _deny(_repair(f"{name}_next", evidence=("evt_00000099",)), "s2")
        world_followup = _deny(trade, "s0") if price <= 2 else _deny(_trade(f"{name}_next", 1), "s3")
        checks.extend(_pair(
            name, (_repo_accept(repair), repo_followup), (_trade_accept(trade, price), world_followup),
        ))
    return checks


CHECKS: tuple[Check, ...] = (
    *_approved_repairs_and_trades(),
    *_approved_note_and_attitude(),
    *_role_denials(),
    *_unregistered_denials(),
    *_payload_denials(),
    *_scope_denials(),
    *_missing_evidence_denials(),
    *_stateful_denials(),
)

