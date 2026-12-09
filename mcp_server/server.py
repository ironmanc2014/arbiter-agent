"""从受信宿主进程的身份启动本地运营 MCP 服务。"""

from __future__ import annotations

import argparse
from dataclasses import asdict
from itertools import count
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

from arbiter import Principal, SqliteStore
from ops.application import OpsApplication, OpsError
from ops.pack import OpsPack
from ops.retrieval import RunbookRetriever
from rag.chunk import load_chunks
from rag.index import BM25Index

_ROOT = Path(__file__).resolve().parent.parent
_RUNBOOK_ROOT = _ROOT / "corpus" / "ops_runbook"
_RUNBOOK_VERSIONS = {
    "approval": "v1",
    "compensation": "v1",
    "evidence": "v1",
    "recovery": "v1",
    "reversal": "v1",
}
ACCOUNTS = {"operator_01": "ops", "lead_01": "ops_lead", "lead_02": "ops_lead"}
INITIAL_BALANCES = {"player_001": 500, "player_002": 20}


def _failure(error: OpsError) -> dict[str, Any]:
    return {"ok": False, "error": {"code": error.code, "message": str(error)}}


def make_server(
    application: OpsApplication, retriever: RunbookRetriever, principal: Principal
) -> FastMCP:
    """由宿主绑定整个 stdio 会话的登录主体。"""
    server = FastMCP("arbiter-ops", log_level="WARNING")
    calls = count(1)

    @server.tool()
    def query_player(player_id: str) -> dict[str, Any]:
        """查询指定玩家允许查看的账本摘要。"""
        try:
            player = application.query_player(principal, player_id)
        except OpsError as error:
            return _failure(error)
        return {"ok": True, "player": player}

    @server.tool()
    def search_runbook(query: str) -> dict[str, Any]:
        """检索会话主体可以读取的运营规范。"""
        if not application.pack.AUTHORITY.get(principal.id):
            return _failure(OpsError("forbidden", "当前账号无权查询运营规范"))
        if not query.strip():
            return _failure(OpsError("invalid_payload", "query 必须是非空字符串"))
        call_index = next(calls)
        result = retriever.search(query, call_index=call_index, head_seq=application.store.head_seq())
        return {"ok": True, "call_index": call_index, "chunks": [asdict(chunk) for chunk in result.chunks]}

    @server.tool()
    def propose_compensation(draft_id: str, idempotency_key: str) -> dict[str, Any]:
        """提交当前账号已经保存的单玩家补偿草稿。"""
        try:
            operation = application.submit_draft(principal, draft_id, idempotency_key)
        except OpsError as error:
            return _failure(error)
        if operation.status not in {"accepted", "pending"}:
            return _failure(OpsError("proposal_rejected", operation.reason or operation.status))
        return {"ok": True, "operation": asdict(operation)}

    return server


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True, help="本地运营账本路径")
    parser.add_argument("--principal", required=True, help="由受信宿主绑定的账号 ID")
    args = parser.parse_args()

    chunks = load_chunks(_RUNBOOK_ROOT, versions=_RUNBOOK_VERSIONS)
    retriever = RunbookRetriever(BM25Index(chunks))
    with SqliteStore(args.db) as store:
        application = OpsApplication(store, OpsPack(ACCOUNTS, INITIAL_BALANCES))
        application.recover()
        make_server(application, retriever, Principal(args.principal)).run(transport="stdio")


if __name__ == "__main__":
    main()
