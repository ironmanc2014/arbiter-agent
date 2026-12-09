"""用真实模型生成补偿草稿，并记录完整运营会话的端点用量。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import Any
from urllib.parse import urlsplit

from arbiter import Principal, SqliteStore, replay_from_genesis
from arbiter.tokenizer import HeuristicCounter
from ops.application import OpsApplication, OpsError
from ops.model_transport import MeteredChat
from ops.loop import OpsAgent
from ops.pack import OpsPack
from ops.retrieval import RunbookRetriever
from rag.chunk import load_chunks
from rag.index import BM25Index

_ROOT = Path(__file__).resolve().parents[1]
_RUNBOOKS = _ROOT / "corpus" / "ops_runbook"
_VERSIONS = dict.fromkeys(("approval", "compensation", "evidence", "recovery", "reversal"), "v1")
_INSTRUCTION = "给 player_001 补发 1 金币，原因：活动结算遗漏"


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
