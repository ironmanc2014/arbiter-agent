"""单玩家指令经只读工具生成持久化草稿的回归。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from arbiter import Principal, SqliteStore
from arbiter.tokenizer import HeuristicCounter
from bench.scripted_model import ScriptedTransport, ok_response
from ops.application import OpsApplication
from ops.loop import OpsAgent
from ops.pack import OpsPack
from ops.retrieval import RunbookRetriever
from rag.chunk import load_chunks
from rag.index import BM25Index

_INSTRUCTION = "给 player_001 补发 100 金币，原因：活动结算遗漏"
_CHUNK_ID = "manual@v1#rule"


def _tool(name: str, **args: str) -> str:
    return json.dumps({"action": "tool", "tool": name, "args": args}, ensure_ascii=False)


class OpsAgentTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(prefix="arbiter-ops-agent-")
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        (root / "manual").mkdir()
        (root / "manual" / "v1.md").write_text(
            "# 示例规范\n\n## 补偿审批 {#rule}\n\n运营补偿须由另一名主管审批。\n",
            encoding="utf-8",
        )
        self.store = SqliteStore(root / "ops.db")
        self.addCleanup(self.store.close)
        pack = OpsPack({"operator_01": "ops"}, {"player_001": 500})
        self.application = OpsApplication(self.store, pack)
        self.retriever = RunbookRetriever(BM25Index(load_chunks(root)))
        self.operator = Principal("operator_01")

    def agent(self, transport: ScriptedTransport) -> OpsAgent:
        return OpsAgent(self.application, self.retriever, transport, counter=HeuristicCounter())

    def scripts(self, amount: int = 100) -> ScriptedTransport:
        return ScriptedTransport([
            _tool("query_player", player_id="player_001"),
            _tool("search_runbook", query="补偿审批"),
            ok_response("compensation", {
                "player_id": "player_001", "amount": amount,
                "reason": "活动结算遗漏", "citations": [_CHUNK_ID],
            }),
        ])

    def test_tools_are_delivered_and_generate_a_draft_before_submission(self) -> None:
        transport = self.scripts()
        result = self.agent(transport).run(self.operator, "session-1", _INSTRUCTION)
        self.assertEqual(result.status, "draft_ready", result.reason)
        self.assertEqual(result.actions, ("query_player", "search_runbook", "create_draft"))
        self.assertIn('"balance":500', transport.requests[1].prompt)
        self.assertIn(_CHUNK_ID, transport.requests[2].prompt)
        connection = self.store.raw_connection()
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM ops_drafts").fetchone()[0], 1)
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM tickets").fetchone()[0], 0)
        self.assertEqual(self.store.event_count(), 0)
        application = self.application.submit_draft(self.operator, result.draft_id, "once")
        self.assertEqual(application.status, "pending")
        self.assertEqual(self.store.event_count(), 0)

    def test_clarification_does_not_call_a_model(self) -> None:
        transport = ScriptedTransport([])
        result = self.agent(transport).run(self.operator, "session-1", "给 player_001 补发金币")
        self.assertEqual(result.status, "needs_clarification", result.reason)
        self.assertIn("amount", result.plan.missing)
        self.assertEqual(transport.calls, 0)

    def test_model_cannot_change_the_planned_amount(self) -> None:
        result = self.agent(self.scripts(amount=200)).run(self.operator, "session-1", _INSTRUCTION)
        self.assertEqual((result.status, result.error_code), ("failed", "intent_mismatch"))
        self.assertIsNone(result.draft_id)
        self.assertEqual(self.store.raw_connection().execute("SELECT COUNT(*) FROM ops_drafts").fetchone()[0], 0)
        self.assertEqual(self.store.event_count(), 0)

