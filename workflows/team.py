"""Domain-independent agent handoffs. The host supplies all capabilities."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

Tool = Callable[..., Any]


@dataclass(frozen=True)
class Handoff:
    destination: str | None
    payload: dict[str, Any]


@dataclass(frozen=True)
class Role:
    name: str
    run: Callable[[dict[str, Any], Mapping[str, Tool]], Handoff]
    tools: tuple[str, ...] = ()
    destinations: tuple[str, ...] = ()


class Team:
    """Trusted host code registers handlers, allowed transitions and tool grants."""

    def __init__(self, roles: Iterable[Role], entry: str, *, max_steps: int = 16) -> None:
        members = tuple(roles)
        self.roles = MappingProxyType({role.name: role for role in members})
        if len(self.roles) != len(members) or entry not in self.roles or max_steps < 1:
            raise ValueError("invalid team or entry role")
        for role in members:
            if set(role.destinations) - self.roles.keys():
                raise ValueError(f"unregistered handoff for {role.name}")
        self.entry = entry
        self.max_steps = max_steps

    def step(
        self, name: str, payload: dict[str, Any], tools: Mapping[str, Tool], *, completed: int,
    ) -> Handoff:
        if completed >= self.max_steps:
            raise ValueError("agent handoff budget exhausted")
        role = self.roles[name]
        granted = MappingProxyType({key: tools[key] for key in role.tools})
        output = role.run(deepcopy(payload), granted)
        if output.destination is not None and output.destination not in role.destinations:
            raise ValueError(f"{name} cannot hand off to {output.destination}")
        return output

    def run(self, payload: dict[str, Any], tools: Mapping[str, Tool]) -> tuple[list[str], dict]:
        name: str | None = self.entry
        history = []
        while name is not None:
            output = self.step(name, payload, tools, completed=len(history))
            history.append(name)
            name, payload = output.destination, output.payload
        return history, payload
