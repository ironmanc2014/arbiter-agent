"""Durable, authenticated workflows around Arbiter's draft and approval APIs."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, TypedDict

from langchain.agents import create_agent
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from langsmith import tracing_context

from arbiter import Principal
from ops.application import OpsApplication, OpsError
from ops.retrieval import RunbookRetriever
from workflows.team import Handoff, Role, Team


class State(TypedDict):
    workflow_id: str
    owner: str
    kind: str
    instruction: str
    status: str
    result: dict
    history: list[str]
    next_role: str | None
    resolution: dict | None


def _submit(data, tools):
    op = tools["submit_draft"](draft_id=data["draft_id"])
    return Handoff("approval" if op["status"] == "pending" else None, op)


def _approve(data, tools):
    human = interrupt({"ticket_id": data["ticket_id"], "request": data["request"]})
    op = tools["resolve_ticket"](ticket_id=data["ticket_id"], **human)
    return Handoff(None, {**op, "request": data["request"]})


def _research(data, tools):
    evidence = tools["research_runbook"](question=data["question"])
    return Handoff("reviewer", {**data, **evidence})


def _review(data, tools):
    answer = tools["review_evidence"](question=data["question"], sources=data["sources"])
    return Handoff(None, {**data, "answer": answer, "status": "completed"})


_TEAMS = {
    "compensation": Team([
        Role("submitter", _submit, ("submit_draft",), ("approval",)),
        Role("approval", _approve, ("resolve_ticket",)),
    ], "submitter"),
    "review": Team([
        Role("researcher", _research, ("research_runbook",), ("reviewer",)),
        Role("reviewer", _review, ("review_evidence",)),
    ], "researcher"),
}


@dataclass(frozen=True)
class WorkflowDefinition:
    """A team supplied by trusted host code. Its checkpoint is private to its owner."""

    team: Team
    tools: Callable[[Principal], dict[str, Callable]]


class WorkflowService:
    """Call on the ledger's owner thread, like OpsApplication itself."""

    def __init__(
        self, checkpoint_path: str | Path, application: OpsApplication, retriever: RunbookRetriever,
        *, tracing: bool = False, review_model=None,
        workflows: dict[str, WorkflowDefinition] | None = None,
    ):
        self.application = application
        self.retriever = retriever
        self.review_model = review_model
        self.tracing = tracing
        self.extensions = dict(workflows or {})
        if self.extensions.keys() & _TEAMS.keys():
            raise ValueError("工作流名称与内置团队重复")
        self.teams = {**_TEAMS, **{name: entry.team for name, entry in self.extensions.items()}}
        path = Path(checkpoint_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(str(path), check_same_thread=False)
        saver = SqliteSaver(self.connection, serde=JsonPlusSerializer(allowed_msgpack_modules=[]))
        builder = StateGraph(State)
        for name in sorted({name for team in self.teams.values() for name in team.roles}):
            builder.add_node(name, self._node(name))
            builder.add_conditional_edges(name, self._route)
        builder.add_conditional_edges(START, self._route)
        self.graph = builder.compile(checkpointer=saver)

    @staticmethod
    def _route(state: State):
        return state["next_role"] or END

    def _node(self, name):
        def run(state: State, runtime) -> dict:
            team = self.teams[state["kind"]]
            model = (runtime.context or {}).get("model")
            extension = self.extensions.get(state["kind"])
            tools = (extension.tools(Principal(state["owner"])) if extension
                     else self._capabilities(state, model))
            handoff = team.step(name, state["result"], tools, completed=len(state["history"]))
            return {
                "result": handoff.payload, "next_role": handoff.destination,
                "history": [*state["history"], name],
                "status": handoff.payload.get("status", "running" if handoff.destination else "completed"),
                "resolution": handoff.payload.get("resolution"),
            }
        return run

    def _capabilities(self, state: State, model) -> dict[str, Callable]:
        principal = Principal(state["owner"])

        def submit_draft(draft_id: str) -> dict:
            """Submit the workflow owner's validated draft with a stable operation key."""
            op = self.application.submit_draft(principal, draft_id, "workflow:" + state["workflow_id"])
            ticket = self.application.store.get_ticket(op.ticket_id) if op.ticket_id else None
            return {**asdict(op), "request": dict(ticket.payload) if ticket else {}}

        def resolve_ticket(ticket_id: str, approver: str, decision: str, reason: str) -> dict:
            """Resolve a bound ticket using a previously authenticated human decision."""
            operation = self.application.approve(Principal(approver), ticket_id, decision, reason)
            return {**asdict(operation), "resolution": self.application.approval_record(ticket_id)}

        def research_runbook(question: str) -> dict:
            """Find source passages for a read-only review."""
            head = self.application.store.head_seq()
            sources = {}

            def search_runbook(query: str) -> list[dict]:
                """Search the published operations runbook for evidence relevant to a question."""
                chunks = self.retriever.search(query, call_index=0, head_seq=head).chunks
                found = [asdict(chunk) for chunk in chunks]
                sources.update((chunk["chunk_id"], chunk) for chunk in found)
                return found

            search_tool = StructuredTool.from_function(search_runbook)
            if model is None:
                search_tool.invoke({"query": question})
            else:
                researcher = create_agent(
                    model, tools=[search_tool], name="runbook_researcher",
                    system_prompt="为下一位复核员查找资料。调用 search_runbook 检索适用于用户问题的规范。",
                )
                researcher.invoke({"messages": [{"role": "user", "content": question}]},
                                  {"recursion_limit": 8})
            return {"sources": list(sources.values())}

        def review_evidence(question: str, sources: list[dict]) -> str:
            """Summarize only the collected evidence without business operations."""
            if not sources:
                return "未检索到支持该问题的规范条款。"
            evidence = "\n\n".join(f"[{s['chunk_id']}] {s['text']}" for s in sources)
            if model is None:
                return evidence
            reviewer = create_agent(
                model, tools=[], name="evidence_reviewer",
                system_prompt="仅依据所给规范。第一句直接回答问题，写明适用的数值、单位或条件，"
                              "并在结论后附上支持该结论的规范 ID。依据不足时说明缺失的依据。",
            )
            message = reviewer.invoke({"messages": [
                {"role": "user", "content": f"问题\n{question}\n\n规范摘录\n{evidence}"},
            ]})["messages"][-1]
            return message.text

        def wrapped(function):
            tool = StructuredTool.from_function(function)
            return lambda **kwargs: tool.invoke(kwargs)

        return {fn.__name__: wrapped(fn) for fn in
                (submit_draft, resolve_ticket, research_runbook, review_evidence)}

    def close(self):
        self.connection.close()

    @staticmethod
    def _config(workflow_id):
        if not isinstance(workflow_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,96}", workflow_id):
            raise OpsError("invalid_payload", "流程 ID 格式无效")
        return {"configurable": {"thread_id": workflow_id}, "run_name": "arbiter-workflow"}

    def _permissions(self, principal):
        grants = self.application.pack.AUTHORITY.get(principal.id, ())
        if "compensation" not in grants:
            raise OpsError("forbidden", "账号没有运营工作流权限")
        return grants

    def _read(self, principal, workflow_id):
        grants = self._permissions(principal)
        state = self.graph.get_state(self._config(workflow_id))
        if state.values and (
            state.values["owner"] == principal.id
            or state.values["kind"] == "compensation" and "revert" in grants
        ):
            return state
        raise OpsError("workflow_not_found", "流程不存在或不可访问")

    @staticmethod
    def _public(values):
        return {k: values[k] for k in ("workflow_id", "owner", "kind", "status", "history", "result")}

    def get(self, principal, workflow_id):
        return self._public(self._read(principal, workflow_id).values)

    def _invoke(self, config, data, model=None):
        with tracing_context(enabled=self.tracing):
            self.graph.invoke(data, config, context={"model": model}, durability="sync")

    def start(self, principal, workflow_id, kind, instruction, *, model=None):
        self._permissions(principal)
        if kind not in self.teams or not isinstance(instruction, str) or not instruction.strip():
            raise OpsError("invalid_payload", "流程类型或输入无效")
        config = self._config(workflow_id)
        state = self.graph.get_state(config)
        if state.values:
            values = state.values
            if principal.id != values["owner"]:
                raise OpsError("workflow_not_found", "流程不存在或不可访问")
            if (kind, instruction) != (values["kind"], values["instruction"]):
                raise OpsError("idempotency_conflict", "流程 ID 已用于不同请求")
            if not state.next or state.interrupts or values.get("resolution"):
                return self._public(values)
            data = None  # Resume an interrupted process at the last completed node.
        else:
            field = {"compensation": "draft_id", "review": "question"}.get(kind, "instruction")
            data = State(
                workflow_id=workflow_id, kind=kind, owner=principal.id, instruction=instruction,
                next_role=self.teams[kind].entry, history=[], status="running", resolution=None,
                result={field: instruction},
            )
        self._invoke(config, data, model if model is not None else self.review_model)
        return self.get(principal, workflow_id)

    def resume(self, principal, workflow_id, decision, reason=""):
        state = self._read(principal, workflow_id)
        values = state.values
        if values["kind"] != "compensation" or "revert" not in self._permissions(principal):
            raise OpsError("forbidden", "审批需要主管身份与补偿票据")
        if values["owner"] == principal.id:
            raise OpsError("self_approval", "发起人不能审批自己的补偿")
        if decision not in ("approve", "deny") or not isinstance(reason, str):
            raise OpsError("invalid_payload", "审批决定或说明无效")
        human = {"approver": principal.id, "decision": decision, "reason": reason}
        if values.get("resolution"):
            if human != values["resolution"]:
                raise OpsError("idempotency_conflict", "已有不同审批决定")
            return self._public(values)
        if not state.next or values["status"] != "pending":
            raise OpsError("idempotency_conflict", "流程没有待处理审批")
        self._invoke(self._config(workflow_id), Command(resume=human))
        final = self.get(principal, workflow_id)
        if final["result"].get("resolution") not in (None, human):
            raise OpsError("idempotency_conflict", "已有不同审批决定")
        return final
