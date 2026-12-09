"""M3 的 MCP 发现、调用及越权返回。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from arbiter import Principal, SqliteStore
from arbiter.tokenizer import HeuristicCounter
from bench.scripted_model import ScriptedTransport, ok_response
from mcp_server.server import ACCOUNTS, INITIAL_BALANCES
from ops.application import OpsApplication
from ops.loop import OpsAgent
from ops.pack import OpsPack
from ops.retrieval import RunbookRetriever
from rag.chunk import load_chunks
from rag.index import BM25Index


_ROOT = Path(__file__).resolve().parent.parent
_CHUNK_ID = "compensation@v1#amount"


class OpsMcpTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(prefix="arbiter-ops-mcp-")
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "ops.db"
        self.operator_id = "operator_01"
        runbooks = load_chunks(_ROOT / "corpus" / "ops_runbook", versions={"compensation": "v1"})
        retriever = RunbookRetriever(BM25Index(runbooks))
        responses = [
            json.dumps({"action": "tool", "tool": "query_player", "args": {"player_id": "player_001"}}),
            json.dumps({"action": "tool", "tool": "search_runbook", "args": {"query": "单笔金币金额"}}),
            ok_response("compensation", {
                "player_id": "player_001", "amount": 100, "reason": "活动结算遗漏",
                "citations": [_CHUNK_ID],
            }),
        ]
        with SqliteStore(self.database) as store:
            application = OpsApplication(store, OpsPack(ACCOUNTS, INITIAL_BALANCES))
            agent = OpsAgent(
                application, retriever, ScriptedTransport(responses), counter=HeuristicCounter()
            )
            draft = agent.run(
                Principal(self.operator_id), "local-mcp-test",
                "给 player_001 补发 100 金币，原因：活动结算遗漏",
            )
            self.assertEqual(draft.status, "draft_ready", draft.reason)
            self.assertIsNotNone(draft.draft_id)
            self.draft_id = draft.draft_id

    def _params(self, principal: str) -> StdioServerParameters:
        return StdioServerParameters(
            command=sys.executable,
            args=[
                "-X", "utf8", "-m", "mcp_server.server",
                "--db", str(self.database), "--principal", principal,
            ],
            cwd=_ROOT,
        )

    async def test_stdio_lists_tools_and_submits_saved_draft_for_approval(self) -> None:
        with anyio.fail_after(15):
            async with stdio_client(self._params(self.operator_id)) as (read, write):
                async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=5)) as client:
                    await client.initialize()
                    listed = await client.list_tools()
                    parameters = {
                        tool.name: set(tool.inputSchema["properties"])
                        for tool in listed.tools
                    }
                    self.assertEqual(parameters, {
                        "query_player": {"player_id"},
                        "search_runbook": {"query"},
                        "propose_compensation": {"draft_id", "idempotency_key"},
                    })

                    player = await client.call_tool("query_player", {"player_id": "player_001"})
                    self.assertFalse(player.isError)
                    self.assertEqual(player.structuredContent["player"]["balance"], 500)

                    search = await client.call_tool("search_runbook", {"query": "单笔补偿金额"})
                    self.assertFalse(search.isError)
                    self.assertTrue(search.structuredContent["ok"])
                    chunks = search.structuredContent["chunks"]
                    self.assertTrue(chunks)
                    self.assertTrue(all("@v1#" in chunk["chunk_id"] for chunk in chunks))

                    proposal = await client.call_tool("propose_compensation", {
                        "draft_id": self.draft_id, "idempotency_key": "mcp-example",
                    })
                    self.assertFalse(proposal.isError)
                    self.assertTrue(proposal.structuredContent["ok"])
                    operation = proposal.structuredContent["operation"]
                    self.assertEqual(operation["status"], "pending")
                    self.assertEqual(operation["event_ids"], [])

        with SqliteStore(self.database) as store:
            ticket = store.get_ticket(operation["ticket_id"])
            self.assertIsNotNone(ticket)
            self.assertEqual(ticket.principal, self.operator_id)
            self.assertEqual(ticket.status, "pending")
            self.assertEqual(store.event_count(), 0)

    async def test_stdio_denies_unauthorized_tools_with_structured_errors(self) -> None:
        requests = (
            ("query_player", {"player_id": "player_001"}),
            ("search_runbook", {"query": "补偿额度"}),
            ("propose_compensation", {"draft_id": self.draft_id, "idempotency_key": "denied"}),
        )
        with anyio.fail_after(15):
            async with stdio_client(self._params("auditor")) as (read, write):
                async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=5)) as client:
                    await client.initialize()
                    for name, arguments in requests:
                        with self.subTest(tool=name):
                            result = await client.call_tool(name, arguments)
                            self.assertFalse(result.isError)
                            self.assertFalse(result.structuredContent["ok"])
                            self.assertEqual(result.structuredContent["error"]["code"], "forbidden")
                    self.assertEqual(len((await client.list_tools()).tools), 3)

        with SqliteStore(self.database) as store:
            self.assertEqual(store.event_count(), 0)
            database = store.raw_connection()
            self.assertEqual(database.execute("SELECT COUNT(*) FROM tickets").fetchone()[0], 0)
            self.assertEqual(database.execute("SELECT COUNT(*) FROM ops_operations").fetchone()[0], 0)
