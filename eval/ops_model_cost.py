"""用真实模型生成补偿草稿，并记录完整运营会话的端点用量。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import Any
from urllib.parse import urlsplit

from arbiter import Principal, SqliteStore, replay_from_genesis
from arbiter.reasoner import ModelRequest, TransportFailure, TransportTimeout
from arbiter.tokenizer import HeuristicCounter
from ops.application import OpsApplication, OpsError
from ops.loop import OpsAgent
from ops.pack import OpsPack
from ops.retrieval import RunbookRetriever
from rag.chunk import load_chunks
from rag.index import BM25Index

_ROOT = Path(__file__).resolve().parents[1]
_RUNBOOKS = _ROOT / "corpus" / "ops_runbook"
_VERSIONS = dict.fromkeys(("approval", "compensation", "evidence", "recovery", "reversal"), "v1")
_INSTRUCTION = "给 player_001 补发 1 金币，原因：活动结算遗漏"
_MAX_OUTPUT_TOKENS = 512


@dataclass(slots=True)
class Call:
    number: int
    prompt_sha: str
    attempt: int
    status: str = "request_failed"
    input_tokens: int | None = None
    output_tokens: int | None = None
    latency_ms: float = 0
    returned_model: str | None = None


class MeteredChat:
    """一次 complete 对应一次 HTTP 尝试。SDK 自动重试由调用方关闭。"""

    def __init__(self, client: Any, model: str) -> None:
        self.client = client
        self.model = model
        self.calls: list[Call] = []

    def complete(self, request: ModelRequest) -> str:
        from openai import APITimeoutError, OpenAIError

        call = Call(len(self.calls) + 1, request.prompt_sha, request.attempt)
        self.calls.append(call)
        start = perf_counter()
        try:
            response = self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": "按 JSON 契约输出一个动作。"},
                    {"role": "user", "content": request.prompt},
                ],
                temperature=0,
                max_tokens=_MAX_OUTPUT_TOKENS,
                response_format={"type": "json_object"},
            )
            usage = getattr(response, "usage", None)
            call.input_tokens = getattr(usage, "prompt_tokens", None)
            call.output_tokens = getattr(usage, "completion_tokens", None)
            call.returned_model = getattr(response, "model", None)
            content = response.choices[0].message.content if response.choices else None
            if not content:
                call.status = "empty_content"
                raise TransportFailure("端点未返回可解析的 content")
            call.status = "response"
            return content
        except APITimeoutError:
            call.status = "timeout"
            raise TransportTimeout("模型请求超时") from None
        except OpenAIError as error:
            status = getattr(error, "status_code", None)
            call.status = f"http_{status}" if status is not None else type(error).__name__
            raise TransportFailure(call.status) from None
        finally:
            call.latency_ms = round((perf_counter() - start) * 1000, 3)

    def report(self) -> dict[str, Any]:
        input_values = [call.input_tokens for call in self.calls if call.input_tokens is not None]
        output_values = [call.output_tokens for call in self.calls if call.output_tokens is not None]
        return {
            "model": self.model,
            "max_output_tokens": _MAX_OUTPUT_TOKENS,
            "model_calls": len(self.calls),
            "model_retries": sum(call.attempt > 1 for call in self.calls),
            "calls_with_usage": sum(
                call.input_tokens is not None and call.output_tokens is not None for call in self.calls
            ),
            "input_reported_calls": len(input_values),
            "output_reported_calls": len(output_values),
            "input_tokens": sum(input_values) if input_values else None,
            "output_tokens": sum(output_values) if output_values else None,
            "calls": [asdict(call) for call in self.calls],
        }


def run_session(store: SqliteStore, transport: MeteredChat) -> dict[str, Any]:
    operator = Principal("operator_01")
    supervisor = Principal("lead_01")
    pack = OpsPack({"operator_01": "ops", "lead_01": "ops_lead"}, {"player_001": 500})
    application = OpsApplication(store, pack)
    retriever = RunbookRetriever(BM25Index(load_chunks(_RUNBOOKS, versions=_VERSIONS)))
    agent = OpsAgent(application, retriever, transport, counter=HeuristicCounter())
    start = perf_counter()
    steps: list[dict[str, Any]] = []
    try:
        draft = agent.run(operator, "model-cost", _INSTRUCTION)
        steps.append(
            {
                "stage": "draft",
                "status": draft.status,
                "actions": draft.actions,
                "error_code": draft.error_code,
            }
        )
        if draft.status != "draft_ready" or draft.draft_id is None:
            raise OpsError(draft.error_code or draft.status, "草稿未生成")

        pending = application.submit_draft(operator, draft.draft_id, "model-cost-apply")
        steps.append({"stage": "propose", "status": pending.status})
        if pending.status != "pending" or pending.ticket_id is None or list(store.events()):
            raise OpsError("incorrect_pending", "申请未进入待审批状态或已提前入账")

        approved = application.approve(supervisor, pending.ticket_id, "approve", "夹具主管审批")
        steps.append({"stage": "approve", "status": approved.status})
        granted = application.query_player(operator, "player_001")
        if approved.status != "accepted" or granted["balance"] != 501:
            raise OpsError("incorrect_approval", "主管审批后余额应为 501")

        reverted = application.revert(supervisor, approved.operation_id, "夹具复核", "model-cost-revert")
        steps.append({"stage": "revert", "status": reverted.status})
        final = application.query_player(operator, "player_001")
        event_types = [event.type for event in store.events()]
        if (
            reverted.status != "accepted"
            or final["balance"] != 500
            or final["daily_granted"] != 1
            or event_types != ["compensated", "reverted"]
            or replay_from_genesis(store, pack) != application.kernel.state()
        ):
            raise OpsError("incorrect_revert", "冲正、当日毛额或独立重放核对失败")
        status, error_code = "passed", None
    except OpsError as error:
        status, error_code = "failed", error.code
    return {
        "status": status,
        "error_code": error_code,
        "instruction": _INSTRUCTION,
        "steps": steps,
        "events": [event.type for event in store.events()],
        "session_ms": round((perf_counter() - start) * 1000, 3),
        **transport.report(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default=os.environ.get("ARBITER_MODEL"))
    parser.add_argument("--base-url", default=os.environ.get("ARBITER_BASE_URL"))
    parser.add_argument("--timeout", type=float, default=60)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if not args.model or not args.timeout > 0:
        parser.error("需要设置模型 ID 与正数超时")
    host = urlsplit(args.base_url).hostname if args.base_url else None
    local = host in {"localhost", "127.0.0.1", "::1"}
    key = "local" if local else os.environ.get("ARBITER_API_KEY") or os.environ.get("OPENAI_API_KEY")
    if not key:
        parser.error("端点需要 ARBITER_API_KEY 或 OPENAI_API_KEY")

    from openai import OpenAI

    with (
        OpenAI(api_key=key, base_url=args.base_url, timeout=args.timeout, max_retries=0) as client,
        TemporaryDirectory(prefix="arbiter-ops-model-") as directory,
        SqliteStore(Path(directory) / "ops.sqlite3") as store,
    ):
        result = run_session(store, MeteredChat(client, args.model))
    content = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        with args.out.open("x", encoding="utf-8") as file:
            file.write(content)
    sys.stdout.write(content)
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
