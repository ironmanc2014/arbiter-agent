"""最小 Agent 循环：装配 → 模型 → （读）→ 装配 → …… → 提案。

这一版只接两个**读**工具。重点是让「一次读取如何进入下一轮请求」变得可观测：

    round 1  装配 → 模型说「读 src/units.py」
              ↓ 工具从固定版本的事实层读
    round 2  装配（含读取内容 + 可引用事件）→ 模型给出提案

读取记录在 `ReadTrace` 里，而「是否真的投递」由**这一轮装配是否包含它**决定，
不是由「工具读成功了」决定。这两件事差得很远：读到了但没塞进请求，等于没看见。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

from arbiter.composer import Assembly, Composer, PromptTemplate
from arbiter.evidence import EvidenceView, ResolvedTask
from arbiter.models import Proposal, Principal, Verdict
from arbiter.reasoner import Reasoner
from arbiter.tools import ReadTrace, ToolOutcome

from packs import repo
from packs.repo_tools import TOOL_MANIFEST, RepoTools

CONTRACT_BASE = (
    '输出 JSON：{"type":"write_files","payload":{"files":[{"path","content"}]},'
    '"evidence":[...]}。evidence 必须是本轮上下文里出现过的可引用事件 id。'
)

# 变体只加一句话，其余完全不变——这样它的效果能被单独量出来。
# 实测动机：基线里 9/20 的失败是模型一轮吐出 6 个 JSON 对象、
# 或者自己伪造 `<system>{"result":...}</system>` 继续演下去。
CONTRACT_SINGLE_ACTION = (
    CONTRACT_BASE
    + "\n每轮只输出**一个** JSON 动作，输出完就停。"
    "如果这个动作是工具调用，停下来等待真实结果返回后再继续；"
    "不要自己编造工具结果，也不要在一轮里连续输出多个 JSON 对象。"
)

PROMPT_VARIANTS: dict[str, str] = {
    "baseline": CONTRACT_BASE,
    "single_action": CONTRACT_SINGLE_ACTION,
}


def variant_from_env() -> str:
    name = os.environ.get("ARBITER_PROMPT", "baseline")
    return name if name in PROMPT_VARIANTS else "baseline"


def template_for(variant: str = "baseline") -> PromptTemplate:
    return PromptTemplate(
        system=REPO_TEMPLATE_SYSTEM,
        tools=REPO_TEMPLATE_TOOLS,
        contract=PROMPT_VARIANTS.get(variant, CONTRACT_BASE),
    )


REPO_TEMPLATE_SYSTEM = "你是仓库维护代理。你不能直接改文件，只能提交提案。"

REPO_TEMPLATE_TOOLS = (
    "只读工具（用 {\"action\":\"tool\",\"tool\":...,\"args\":{...}} 调用）：\n"
    f"  {TOOL_MANIFEST[0]}()  列出可读文件\n"
    f"  {TOOL_MANIFEST[1]}(path)  读取文件内容\n"
    "写操作没有工具——只能提交 write_files 提案。"
)

REPO_TEMPLATE = template_for("baseline")

MAX_ROUNDS = 4


def feedback_note(verdict: Any) -> str:
    """把拒稿理由变成模型能照做的指令。

    实测教训：只说「『tests/test_tags.py』已冻结」时，模型会**换一个测试文件**再试——
    它把「这个文件不行」理解成了「换个文件就行」。所以冻结类拒稿必须说清是**规则**。
    """
    reason = str(getattr(verdict, "reason", ""))
    if "冻结" in reason:
        return (
            "规则：tests/ 下**任何**文件都不可修改——它们是判分依据，不是换一个文件就能过。"
            "请只修改 src/ 下的实现。"
        )
    layer = getattr(verdict, "layer", "?")
    return f"上一份提案被拒（{layer}）：{reason}。请只提交一个符合约束的 JSON 动作。"


@dataclass(slots=True)
class AgentRun:
    proposal: Proposal | None = None
    verdict: Verdict | None = None
    trace: ReadTrace = field(default_factory=ReadTrace)
    rounds: int = 0
    model_calls: int = 0
    assembly: Assembly | None = None
    failure: str = ""
    # 逐轮决策：模型这一轮是"要读"还是"给提案"。空读出问题时要靠它解释。
    decisions: list[dict[str, Any]] = field(default_factory=list)
    # 提案被闸门拒了几次。被拒之后把理由喂回去，下一次才不会重犯同一条。
    rejections: int = 0
    # 每次拒稿的原始理由。**第一条才是实质性的**——重提若原样再来一次，
    # 会被幂等判成「重复的 proposal_id」，那条理由会把真正的原因盖掉。
    rejections_log: list[dict[str, Any]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.verdict is not None and self.verdict.accepted


def run_agent(
    store: Any,
    kernel: Any,
    transport: Any,
    *,
    principal: Principal | None = None,
    goal: str = "让仓库里的测试全部通过",
    max_rounds: int = MAX_ROUNDS,
    budget: int = 2048,
    reserve: int = 400,
    max_attempts: int = 2,
    max_rejections: int = 1,
    rejection_feedback: bool = True,
    final_round_hint: bool = True,
    template: PromptTemplate | None = None,
) -> AgentRun:
    """跑一次完整的读-写循环。"""
    dev = principal or Principal("dev")
    run = AgentRun()
    state = kernel.state()
    head_seq = store.head_seq()
    view = EvidenceView.build(store, repo, dev, head_seq)

    assembler = Composer(repo, template or REPO_TEMPLATE, budget=budget, reserve=reserve)
    reasoner = Reasoner(transport, max_attempts=max_attempts)
    tools = RepoTools(store, dev, head_seq)
    task = ResolvedTask(kind="fix", params={"goal": goal})

    pending: list[ToolOutcome] = []
    notes: list[str] = []

    # 轮次预算按**步**算，拒稿额外给一步。
    # 之前用固定 range(max_rounds)，最后一轮才被拒的题连重提的机会都没有——
    # 实测里 none_input 就是这样：第 4 轮首次被拒，直接出局。
    budget = max_rounds
    retries = 0
    round_index = 0

    while round_index < budget:
        round_index += 1
        run.rounds = round_index
        remaining = budget - round_index + 1
        if remaining == 1 and final_round_hint:
            notes.append("这是最后一轮：信息够就直接提交提案，不要再发起新的读取。")

        assembly = assembler.assemble(
            task, view, state, tool_results=pending, notes=notes
        )
        run.assembly = assembly
        if not assembly.sendable:
            run.failure = f"装配不可发送：{assembly.status}｜{assembly.reason}"
            return run

        run.trace.mark_staged(assembly.prompt_sha, assembly.tool_calls_included)

        outcome = reasoner.reason(assembly)
        run.model_calls += outcome.attempts

        run.decisions.append(
            {
                "round": round_index,
                "action": (
                    "tool" if outcome.tool_call is not None
                    else ("proposal" if outcome.ok else "failed")
                ),
                "tool": outcome.tool_call.tool if outcome.tool_call else "",
                "purpose": outcome.tool_call.purpose if outcome.tool_call else "",
                "attempts": outcome.attempts,
                "prompt_sha": assembly.prompt_sha,
                "included_reads": sorted(assembly.tool_calls_included),
                "errors": list(outcome.errors),
                "feedback": notes[-1] if notes else None,
                "remaining_rounds": remaining,
            }
        )

        if not outcome.ok:
            run.failure = f"推理失败（{outcome}）：{' / '.join(outcome.errors[-2:])}"
            return run

        run.trace.confirm_delivered(
            assembly.prompt_sha, tuple(assembly.evidence_ids), assembly.tool_calls_included
        )

        if outcome.tool_call is not None:
            result = tools.execute(outcome.tool_call)
            run.trace.add(result)
            pending.append(result)
            continue

        assert outcome.proposal is not None
        run.proposal = outcome.proposal
        run.verdict = kernel.propose(dev, outcome.proposal)

        if not run.verdict.rejected:
            return run

        run.rejections += 1
        run.rejections_log.append(
            {"layer": run.verdict.layer, "reason": run.verdict.reason,
             "proposal_id": outcome.proposal.proposal_id}
        )
        if retries >= max_rejections:
            return run
        retries += 1
        budget += 1          # 拒稿给一步重提，不占读取的额度
        if rejection_feedback:
            notes.append(feedback_note(run.verdict))

    run.failure = f"{max_rounds} 轮内没有给出提案"
    return run
