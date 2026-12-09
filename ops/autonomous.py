"""用真实模型选择补偿草稿回合中的读取和提案动作。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from arbiter import Principal
from arbiter.canonical import CanonicalError
from arbiter.composer import PromptTemplate
from arbiter.evidence import EvidenceView, ResolvedTask
from arbiter.reasoner import ModelTransport
from arbiter.tokenizer import Counter
from arbiter.tools import ToolOutcome

from .application import OpsApplication
from .citation import OpsError, confirmed_delivery
from .loop import AgentResult, OpsAgent
from .planner import plan_compensation
from .retrieval import RunbookRead, RunbookRetriever

MAX_ROUNDS = 5

_READERS = {
    "query_player": '查询玩家用 {"action":"tool","tool":"query_player","args":{"player_id":"玩家 ID"}}',
    "search_runbook": (
        '查询规范用 {"action":"tool","tool":"search_runbook","args":{"query":"补偿 金额 审批"}}。'
        "结合本次任务选择具体的业务关键词。"
    ),
}
_DRAFT_CONTRACT = (
    "草稿原样使用任务参数中的玩家、整数金额和事由。"
    '格式为 {"type":"compensation","payload":{"player_id":"玩家 ID","amount":1,'
    '"reason":"补偿事由","citations":["实际读取的规范片段 ID"]},"evidence":[]}。'
    "从已读规范的方括号标题中逐字复制适用的完整片段 ID。每个片段 ID 单独占用一项。"
)


def _template(reads_remaining: tuple[str, ...]) -> PromptTemplate:
    contract = "本轮只能输出一个读取工具调用的 JSON。" if reads_remaining else _DRAFT_CONTRACT
    return PromptTemplate(
        system=(
            "你是运营补偿助手。根据当前可用的工具和操作契约自行选一个动作。"
            "每次只输出一个 JSON 对象。"
        ),
        tools="\n".join(_READERS[tool] for tool in (reads_remaining or ("search_runbook",))),
        contract=contract,
    )


@dataclass(slots=True)
class ModelTurn:
    index: int
    prompt_sha: str
    attempts: int = 0
    action: str | None = None
    arguments: dict[str, object] | None = None
    status: str = "failed"
    error_code: str = ""
    attempt_errors: tuple[str, ...] = ()
    delivered_chunk_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class AutonomousResult(AgentResult):
    turns: tuple[ModelTurn, ...] = ()


class AutonomousOpsAgent(OpsAgent):
    """规则先核对输入与权限，模型负责挑选只读工具和拟定草稿。"""

    def __init__(
        self,
        application: OpsApplication,
        retriever: RunbookRetriever,
        transport: ModelTransport,
        *,
        counter: Counter | None = None,
        budget: int = 4096,
        reserve: int = 256,
        max_rounds: int = MAX_ROUNDS,
    ) -> None:
        if type(max_rounds) is not int or max_rounds < 1:
            raise ValueError("max_rounds 必须为正整数")
        super().__init__(application, retriever, transport, counter=counter, budget=budget, reserve=reserve)
        self.max_rounds = max_rounds

    def run(
        self, principal: Principal, session_id: str, instruction: str, *,
        on_runbook: Callable[[RunbookRead], None] | None = None,
        on_tool: Callable[[dict[str, object]], None] | None = None,
    ) -> AutonomousResult:
        plan = plan_compensation(instruction)
        if not session_id:
            return AutonomousResult(plan, "failed", error_code="invalid_session", reason="缺少会话 ID")
        if "compensation" not in self.application.pack.AUTHORITY.get(principal.id, ()):
            return AutonomousResult(plan, "failed", error_code="forbidden", reason="没有补偿权限")
        if plan.status != "ready":
            return AutonomousResult(plan, plan.status, reason=plan.detail)

        params = {"player_id": plan.player_id, "amount": plan.amount, "reason": plan.reason}
        task = ResolvedTask("compensation", params)
        actions: list[str] = []
        turns: list[ModelTurn] = []
        tool_results: list[ToolOutcome] = []
        runbook_reads: list[RunbookRead] = []
        delivered_ids: tuple[str, ...] = ()
        cited_ids: tuple[str, ...] = ()
        feedback = ""

        def finish(*, code: str = "", reason: str = "", draft_id: str | None = None) -> AutonomousResult:
            return AutonomousResult(
                plan, "failed" if code else "draft_ready", draft_id=draft_id,
                actions=tuple(actions), error_code=code, reason=reason, turns=tuple(turns),
                delivered_chunk_ids=delivered_ids, cited_chunk_ids=cited_ids,
            )

        for index in range(1, self.max_rounds + 1):
            head = self.application.store.head_seq()
            view = EvidenceView.build(self.application.store, self.application.pack, principal, head)
            missing_tools = tuple(tool for tool in _READERS if tool not in actions)
            remaining_reads = "、".join(missing_tools)
            notes = (
                f"还可选择 {self.max_rounds - index + 1} 次动作。待完成的读取工具为 {remaining_reads or '无'}。",
            )
            if feedback:
                notes += (feedback,)
            self.composer.template = _template(missing_tools)
            assembly = self.composer.assemble(
                task, view, self.application.kernel.state(), tool_results=tool_results, notes=notes,
            )
            if not assembly.sendable:
                return finish(code=assembly.status, reason=assembly.reason)

            turn = ModelTurn(index, assembly.prompt_sha)
            turns.append(turn)
            try:
                outcome = self.reasoner.reason(assembly)
                turn.attempts = outcome.attempts
                # 记录错误类别，避免将解析错误里的整段响应写入报告。
                turn.attempt_errors = tuple(error.partition(":")[0] for error in outcome.errors)
                if not outcome.ok:
                    turn.error_code = "model_failed"
                    return finish(code=turn.error_code, reason="、".join(turn.attempt_errors))

                delivery = confirmed_delivery(
                    principal, session_id, assembly, runbook_reads, response_prompt_sha=assembly.prompt_sha,
                )
                delivered_ids = tuple(delivery.chunks)
                turn.delivered_chunk_ids = delivered_ids
                call = outcome.tool_call
                if call is not None:
                    turn.action = call.tool
                    turn.arguments = dict(call.args)
                    if call.tool == "query_player":
                        player = self._query_player(principal, call, index, head, plan.player_id)
                        tool_results.append(player)
                        summary = {"action": call.tool, "player_id": plan.player_id, "status": player.status}
                    elif call.tool == "search_runbook":
                        query = call.args.get("query")
                        if set(call.args) != {"query"} or not isinstance(query, str) or not query.strip():
                            raise OpsError("invalid_payload", "search_runbook 需要非空 query")
                        read = self.retriever.search(query, call_index=index, head_seq=head)
                        runbook_reads.append(read)
                        tool_results.append(read.outcome)
                        if on_runbook is not None:
                            on_runbook(read)
                        summary = {
                            "action": call.tool, "status": read.outcome.status,
                            "retrieved_chunk_ids": [chunk.chunk_id for chunk in read.chunks],
                        }
                    else:
                        raise OpsError("tool_not_allowed", "本会话仅可查询玩家和运营规范")
                    actions.append(call.tool)
                    if on_tool is not None:
                        on_tool(summary)
                    turn.status = "read"
                    feedback = ""
                    continue

                proposal = outcome.proposal
                if proposal is None:
                    raise OpsError("unexpected_action", "模型未返回工具调用或草稿提案")
                turn.action = f"proposal:{proposal.type}"
                if proposal.type != "compensation":
                    raise OpsError("unexpected_action", "本会话仅可保存补偿草稿")
                if (
                    type(proposal.payload.get("amount")) is not int
                    or any(proposal.payload.get(key) != value for key, value in params.items())
                ):
                    raise OpsError("intent_mismatch", "草稿玩家、金额或事由与请求不一致")
                references = proposal.payload.get("citations")
                if isinstance(references, list):
                    cited_ids = tuple(ref for ref in references if isinstance(ref, str))
                if "query_player" not in actions or not runbook_reads:
                    turn.error_code = "tool_prerequisite"
                    turn.status = "rejected"
                    feedback = f"上一份草稿被拒绝。请从待完成工具 {remaining_reads} 中选择一个。"
                    continue
                draft_id = self.application.create_draft(principal, session_id, proposal.payload, delivery=delivery)
                actions.append("create_draft")
                turn.status = "draft_ready"
                return finish(draft_id=draft_id)
            except (OpsError, CanonicalError) as exc:
                turn.error_code = exc.code if isinstance(exc, OpsError) else "invalid_payload"
                turn.status = "rejected"
                return finish(code=turn.error_code, reason=str(exc))

        return finish(code="round_budget", reason="用完动作轮数，尚未生成草稿")
