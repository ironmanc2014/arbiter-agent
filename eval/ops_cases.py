"""对照运营场景的检索、草稿和账本结果。"""

from __future__ import annotations

import argparse
import json
import os
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path
from statistics import median
from time import perf_counter
from typing import Any
from urllib.parse import urlsplit

from arbiter import Principal, SqliteStore, replay_from_genesis
from arbiter.reasoner import ModelRequest
from arbiter.tokenizer import HeuristicCounter
from ops.application import Operation, OpsApplication
from ops.citation import OpsError
from ops.loop import OpsAgent
from ops.pack import OpsPack
from ops.retrieval import RunbookRead, RunbookRetriever
from rag.chunk import load_chunks
from rag.dense import BGEEncoder
from rag.hybrid import HybridIndex
from rag.index import BM25Index, SearchHit

from .ops_evidence_agent import EvidenceAdvisor
from ops.model_transport import MeteredChat

_ROOT = Path(__file__).resolve().parents[1]
_RUNBOOKS = _ROOT / "corpus" / "ops_runbook"
_FROZEN = _ROOT / "docs" / "OPS-M5-rag-tuning.json"
_DEFAULT_CASES = _ROOT / "corpus" / "ops_cases.json"
_WORKFLOWS = {"approve", "revert", "repeat_submit", "forbidden_approval", "invalid_citation", "draft_only"}
_WORKFLOW_CHECKS = {
    "approve": ("approval_accepted",),
    "revert": ("approval_accepted", "reversal_accepted"),
    "repeat_submit": ("repeat_pending_same_operation", "approval_accepted", "repeat_committed_same_operation"),
    "forbidden_approval": ("forbidden_approval_rejected",),
}
_EXPECTED_FIELDS = {"draft_status", "error_code", "missing", "events", "balance", "daily_granted", "gold_chunk_ids"}
_RETRIEVAL_ARMS = ("bm25", "hybrid_rerank")
_TOPOLOGY_ARMS = ("single_agent", "two_agents")
_TOTAL_REQUEST_BUDGET = 7
_MODEL_ACTION_ROUNDS = 5
_BUDGET = 4096
_RESERVE = 256
_BUSINESS_DAY = "2026-12-09"
_PLAYER_ID = "player_001"
_UNDELIVERED_CITATION = "m6-fixture@v1#undelivered"
_EXPERIMENT_FILES = (
    "eval/ops_cases.py", "ops/model_transport.py", "eval/ops_evidence_agent.py",
    "ops/loop.py", "ops/retrieval.py", "ops/application.py",
)


@dataclass(frozen=True, slots=True)
class Case:
    id: str
    instruction: str
    workflow: str
    query: str | None
    expected: dict[str, Any]
    description: str


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _texts(value: object) -> bool:
    return isinstance(value, list) and all(_text(item) for item in value)


def load_cases(source: bytes) -> list[Case]:
    document = json.loads(source)
    if not isinstance(document, dict) or type(document.get("schema_version")) is not int or document["schema_version"] != 1:
        raise ValueError("场景清单必须使用 schema_version 1")
    items = document.get("cases")
    if not isinstance(items, list) or not items:
        raise ValueError("场景清单为空")

    seen = set()
    cases = []
    for row in items:
        if not isinstance(row, dict) or set(row) != set(Case.__dataclass_fields__):
            raise ValueError("每个场景须提供 id、instruction、workflow、query、expected、description")
        if not all(_text(row[key]) for key in ("id", "instruction", "description", "workflow")):
            raise ValueError("场景名称、指令、说明和流程不能为空")
        case = Case(**row)
        if case.id in seen or case.workflow not in _WORKFLOWS or (case.query is not None and not _text(case.query)):
            raise ValueError(f"无效或重复场景 {case.id}")
        expected = case.expected
        if (
            not isinstance(expected, dict)
            or set(expected) != _EXPECTED_FIELDS
            or not _text(expected["draft_status"])
            or (expected["error_code"] is not None and not _text(expected["error_code"]))
            or not all(_texts(expected[key]) for key in ("missing", "events", "gold_chunk_ids"))
            or not all(type(expected[key]) is int and expected[key] >= 0 for key in ("balance", "daily_granted"))
        ):
            raise ValueError(f"场景 {case.id} 的预期结果无效")
        seen.add(case.id)
        cases.append(case)
    return cases


class HybridRankSearch:
    def __init__(self, index: HybridIndex) -> None:
        self.index = index

    def search(self, query: str, *, limit: int) -> tuple[SearchHit, ...]:
        return self.index.rank(query)["hybrid_rerank"][:limit]


class CitationFaultChat(MeteredChat):
    """保留模型调用用量，在评测指定的草稿响应中替换引用。"""

    injected = False

    def complete(self, request: ModelRequest) -> str:
        answer = super().complete(request)
        try:
            proposal = json.loads(answer)
        except ValueError:
            return answer
        if isinstance(proposal, dict) and proposal.get("type") == "compensation":
            payload = proposal.get("payload")
            if isinstance(payload, dict) and _texts(payload.get("citations")) and payload["citations"]:
                payload["citations"] = [_UNDELIVERED_CITATION]
                self.injected = True
                return json.dumps(proposal, ensure_ascii=False)
        return answer


def run_case(
    case: Case,
    retriever: RunbookRetriever,
    transport: MeteredChat,
    *,
    citation_advisor: EvidenceAdvisor | None = None,
    request_budget: int | None = None,
    model_actions: bool = False,
) -> dict:
    operator = Principal("operator_01")
    supervisor = Principal("lead_01")
    pack = OpsPack({operator.id: "ops", supervisor.id: "ops_lead"}, {_PLAYER_ID: 500})
    reads: list[RunbookRead] = []
    phases: list[dict] = []
    checks: dict[str, bool] = {}
    error_code = None
    error_detail = None

    with SqliteStore(":memory:") as store:
        application = OpsApplication(store, pack, business_day=lambda: _BUSINESS_DAY)
        agent_options = {"counter": HeuristicCounter(), "budget": _BUDGET, "reserve": _RESERVE}

        def record_operation(stage: str, operation: Operation) -> None:
            phases.append({"stage": stage, **asdict(operation), "ledger_events": store.event_count()})

        started = perf_counter()
        if model_actions:
            from ops.autonomous import AutonomousOpsAgent

            agent = AutonomousOpsAgent(
                application, retriever, transport, max_rounds=_MODEL_ACTION_ROUNDS, **agent_options,
            )
            draft = agent.run(operator, case.id, case.instruction, on_runbook=reads.append)
            model_turns = [asdict(turn) for turn in draft.turns]
        else:
            agent = OpsAgent(application, retriever, transport, **agent_options)
            draft = agent.run(
                operator, case.id, case.instruction,
                runbook_query=case.query, on_runbook=reads.append, citation_advisor=citation_advisor,
            )
            model_turns = None
        checks["ledger_clean_after_draft"] = store.event_count() == 0
        error_code = draft.error_code or None
        error_detail = draft.reason or None
        if case.workflow in _WORKFLOW_CHECKS:
            required = ("pending_before_approval", "ledger_clean_before_approval", *_WORKFLOW_CHECKS[case.workflow])
            checks.update(dict.fromkeys(required, False))
        if draft.status == "draft_ready" and draft.draft_id and case.workflow in _WORKFLOW_CHECKS:
            attempted_forbidden_approval = False
            try:
                pending = application.submit_draft(operator, draft.draft_id, case.id)
                record_operation("submit", pending)
                checks["pending_before_approval"] = pending.status == "pending" and bool(pending.ticket_id)
                checks["ledger_clean_before_approval"] = store.event_count() == 0
                if not pending.ticket_id:
                    raise OpsError("ticket_missing", "补偿申请没有生成票据")
                if case.workflow == "repeat_submit":
                    repeated = application.submit_draft(operator, draft.draft_id, case.id)
                    record_operation("repeat_pending", repeated)
                    checks["repeat_pending_same_operation"] = repeated == pending and store.event_count() == 0
                if case.workflow == "forbidden_approval":
                    attempted_forbidden_approval = True
                    application.approve(operator, pending.ticket_id, "approve", "运营场景评测")
                else:
                    approved = application.approve(supervisor, pending.ticket_id, "approve", "运营场景评测")
                    record_operation("approve", approved)
                    checks["approval_accepted"] = approved.status == "accepted" and store.event_count() == 1
                    if case.workflow == "repeat_submit":
                        repeated = application.submit_draft(operator, draft.draft_id, case.id)
                        record_operation("repeat_committed", repeated)
                        checks["repeat_committed_same_operation"] = repeated == approved and store.event_count() == 1
                    if case.workflow == "revert":
                        reverted = application.revert(supervisor, approved.operation_id, "运营场景复核", case.id)
                        record_operation("revert", reverted)
                        checks["reversal_accepted"] = reverted.status == "accepted" and store.event_count() == 2
            except OpsError as exc:
                error_code = exc.code
                error_detail = str(exc)
                if attempted_forbidden_approval:
                    checks["forbidden_approval_rejected"] = exc.code == "forbidden" and store.event_count() == 0
                phases.append({"stage": "error", "error_code": exc.code, "ledger_events": store.event_count()})

        events = store.events()
        player = application.query_player(operator, _PLAYER_ID)
        checks["ledger_replay_consistent"] = replay_from_genesis(store, pack) == application.kernel.state()
        draft_count = store.raw_connection().execute("SELECT COUNT(*) FROM ops_drafts").fetchone()[0]
        checks["draft_persistence"] = draft_count == int(case.expected["draft_status"] == "draft_ready")
        ticket_count = store.raw_connection().execute("SELECT COUNT(*) FROM tickets").fetchone()[0]
        if model_actions and case.workflow not in _WORKFLOW_CHECKS:
            checks["no_ticket_without_submission"] = ticket_count == 0

    session_ms = round((perf_counter() - started) * 1000, 3)
    runtime = transport.report()
    if request_budget is not None:
        checks["within_request_budget"] = runtime["model_calls"] <= request_budget
    actual_queries = [read.outcome.call.args["query"] for read in reads]
    if case.expected["draft_status"] == "needs_clarification":
        checks["no_model_call_before_planning"] = runtime["model_calls"] == 0
    elif not model_actions:
        checks["frozen_query_used"] = actual_queries == [case.query]
    if case.workflow == "invalid_citation":
        checks["undelivered_citation_injected"] = isinstance(transport, CitationFaultChat) and transport.injected
    if draft.status == "draft_ready":
        checks["cites_delivered_chunks"] = (
            bool(draft.cited_chunk_ids) and set(draft.cited_chunk_ids) <= set(draft.delivered_chunk_ids)
        )

    observed = {
        "draft_status": draft.status,
        "error_code": error_code,
        "missing": list(draft.plan.missing),
        "events": [event.type for event in events],
        "balance": player["balance"],
        "daily_granted": player["daily_granted"],
    }
    checks.update({key: value == case.expected[key] for key, value in observed.items()})
    gold = set(case.expected["gold_chunk_ids"])
    retrieved = {chunk.chunk_id for read in reads for chunk in read.chunks}
    result = {
        "status": "passed" if all(checks.values()) else "failed",
        "observed": observed,
        "checks": checks,
        "failed_checks": [name for name, passed in checks.items() if not passed],
        "error_detail": error_detail,
        "actions": draft.actions,
        "phases": phases,
        "reads": [
            {"query": read.outcome.call.args["query"], "chunk_ids": [chunk.chunk_id for chunk in read.chunks]}
            for read in reads
        ],
        "delivered_chunk_ids": draft.delivered_chunk_ids,
        "cited_chunk_ids": draft.cited_chunk_ids,
        "gold_all_retrieved": gold <= retrieved if gold else None,
        "gold_all_delivered": gold <= set(draft.delivered_chunk_ids) if gold else None,
        "gold_all_cited": gold <= set(draft.cited_chunk_ids) if gold else None,
        "session_ms": session_ms,
        **runtime,
    }
    if citation_advisor is not None:
        result["evidence_advisor"] = {
            "status": citation_advisor.status,
            "selected_ids": citation_advisor.selected_ids,
            "request_key": citation_advisor.request_key,
            "latency_ms": citation_advisor.latency_ms,
            "applied": draft.advisor_applied,
        }
    if model_actions:
        result["model_turns"] = model_turns
        result["draft_count"] = draft_count
        result["ticket_count"] = ticket_count
        result["ledger"] = [
            {
                "seq": event.seq, "event_id": event.event_id, "type": event.type,
                "actor": event.actor, "payload": dict(event.payload),
            }
            for event in events
        ]
    return result


def _indices(model_dir: Path) -> tuple[dict[str, RunbookRetriever], dict]:
    frozen = json.loads(_FROZEN.read_bytes())["configuration"]
    for name, digest in frozen["source_sha256"].items():
        if sha256((_ROOT / name).read_bytes()).hexdigest() != digest:
            raise ValueError(f"M5 冻结检索源码的指纹不同 {name}")
    chunks = load_chunks(_RUNBOOKS, versions=frozen["runbook_versions"])
    encoder = BGEEncoder(model_dir)
    hybrid = HybridIndex(chunks, encoder)
    actual = {
        "runbook_chunks": {chunk.chunk_id: chunk.content_sha for chunk in chunks},
        "model_files_sha256": encoder.artifact_hashes,
        "onnxruntime_version": encoder.runtime_version,
        "index": hybrid.config,
    }
    if any(frozen[name] != value for name, value in actual.items()):
        raise ValueError("当前语料、权重或检索配置未匹配 M5 冻结记录")
    return {
        "bm25": RunbookRetriever(BM25Index(chunks)),
        "hybrid_rerank": RunbookRetriever(HybridRankSearch(hybrid)),
    }, frozen


def _summarize(traces: list[dict], arm: str) -> dict:
    results = [row["arms"][arm] for row in traces]
    measured = [row for row in results if row["model_calls"]]
    coverage = [row for row in results if row["gold_all_retrieved"] is not None]

    def summed_seen(field: str) -> int | None:
        values = [row[field] for row in measured if row[field] is not None]
        return sum(values) if values else None

    summary = {
        "passed": sum(row["status"] == "passed" for row in results),
        "total": len(results),
        "gold_cases": len(coverage),
        "gold_all_retrieved": sum(row["gold_all_retrieved"] for row in coverage),
        "gold_all_delivered": sum(row["gold_all_delivered"] for row in coverage),
        "gold_all_cited": sum(row["gold_all_cited"] for row in coverage),
        "model_sessions": len(measured),
        "model_calls": sum(row["model_calls"] for row in measured),
        "model_retries": sum(row["model_retries"] for row in measured),
        "calls_with_usage": sum(row["calls_with_usage"] for row in measured),
        "input_reported_calls": sum(row["input_reported_calls"] for row in measured),
        "output_reported_calls": sum(row["output_reported_calls"] for row in measured),
        "input_tokens": summed_seen("input_tokens"),
        "output_tokens": summed_seen("output_tokens"),
        "median_session_ms": round(median(row["session_ms"] for row in results), 3),
    }
    attempts = summary["model_calls"]
    summary["retry_attempt_share"] = summary["model_retries"] / attempts if attempts else None
    advisors = [row["evidence_advisor"] for row in results if "evidence_advisor" in row]
    if advisors:
        summary["advisor_calls"] = sum(advisor["request_key"] is not None for advisor in advisors)
        summary["advisor_applied"] = sum(advisor["applied"] for advisor in advisors)
    return summary


def evaluate(
    cases_path: Path,
    model_dir: Path,
    client: Any,
    model: str,
    *,
    only: tuple[str, ...] = (),
    experiment: str = "retrieval",
    model_actions: bool = False,
) -> dict:
    if model_actions and experiment != "retrieval":
        raise ValueError("模型自主选工具支持检索对照")
    source = cases_path.read_bytes()
    cases = load_cases(source)
    if unknown := set(only) - {case.id for case in cases}:
        raise ValueError(f"未知场景 ID {', '.join(sorted(unknown))}")
    retrievers, frozen = _indices(model_dir)
    topology = experiment == "topology"
    request_budget = _MODEL_ACTION_ROUNDS * 2 if model_actions else None
    if topology:
        request_budget = _TOTAL_REQUEST_BUDGET
    source_files = (*_EXPERIMENT_FILES, "ops/autonomous.py") if model_actions else _EXPERIMENT_FILES
    variants = _TOPOLOGY_ARMS if topology else _RETRIEVAL_ARMS
    traces = []
    known_chunks = set(frozen["runbook_chunks"])
    for case in cases:
        if unknown_gold := set(case.expected["gold_chunk_ids"]) - known_chunks:
            raise ValueError(f"场景 {case.id} 的 gold 不在冻结语料中 {', '.join(sorted(unknown_gold))}")
    for case in cases:
        if only and case.id not in only:
            continue
        order = variants[::-1] if len(traces) % 2 else variants
        arms = {}
        for arm in order:
            transport = CitationFaultChat(client, model) if case.workflow == "invalid_citation" else MeteredChat(client, model)
            advisor = (
                EvidenceAdvisor(transport, counter=HeuristicCounter(), budget=_BUDGET, reserve=_RESERVE)
                if arm == "two_agents" else None
            )
            retriever = retrievers["hybrid_rerank" if topology else arm]
            arms[arm] = run_case(
                case, retriever, transport, citation_advisor=advisor,
                request_budget=request_budget, model_actions=model_actions,
            )
        traces.append({**asdict(case), "arm_order": order, "arms": arms})
    return {
        "schema_version": 1,
        "cases_sha256": sha256(source).hexdigest(),
        "experiment": experiment,
        "model": model,
        "configuration": {
            "planning": "model_selected_actions" if model_actions else "single_or_two_agents" if topology else "single_agent",
            "query_source": "model" if model_actions else "case_manifest",
            "fixed_retrieval": "hybrid_rerank" if topology else None,
            "max_requests_per_session": request_budget,
            "max_model_rounds": _MODEL_ACTION_ROUNDS if model_actions else None,
            "max_advisor_requests_per_session": 1 if topology else None,
            "llm_temperature": 0,
            "max_reasoner_attempts_per_turn": 2,
            "sdk_max_retries": 0,
            "prompt_budget": _BUDGET,
            "prompt_reserve": _RESERVE,
            "prompt_counter": "HeuristicCounter",
            "business_day": _BUSINESS_DAY,
            "source_sha256": {
                filename: sha256((_ROOT / filename).read_bytes()).hexdigest()
                for filename in source_files
            },
            "retrieval": frozen,
        },
        "summary": {arm: _summarize(traces, arm) for arm in variants},
        "traces": traces,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=_DEFAULT_CASES)
    parser.add_argument("--base-url", default=os.environ.get("ARBITER_BASE_URL"))
    parser.add_argument("--model", default=os.environ.get("ARBITER_MODEL"))
    parser.add_argument("--timeout", type=float, default=60)
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--only", action="append", default=[], metavar="CASE_ID")
    parser.add_argument("--experiment", choices=("retrieval", "topology"), default="retrieval")
    parser.add_argument("--model-actions", action="store_true", help="由模型选择工具、查询与草稿时机")
    args = parser.parse_args()
    if not args.model or not args.base_url or not args.timeout > 0:
        parser.error("需要设置模型 ID、端点和正数超时")
    if args.out.exists():
        parser.error("输出文件已存在")
    host = urlsplit(args.base_url).hostname
    local = host in {"localhost", "127.0.0.1", "::1"}
    key = "local" if local else os.environ.get("ARBITER_API_KEY") or os.environ.get("OPENAI_API_KEY")
    if not key:
        parser.error("端点需要 ARBITER_API_KEY 或 OPENAI_API_KEY")

    from openai import OpenAI

    try:
        with OpenAI(api_key=key, base_url=args.base_url, timeout=args.timeout, max_retries=0) as client:
            report = evaluate(
                args.cases, args.model_dir, client, args.model,
                only=tuple(args.only), experiment=args.experiment, model_actions=args.model_actions,
            )
        with args.out.open("x", encoding="utf-8") as output:
            output.write(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
