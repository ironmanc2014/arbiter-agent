"""回归模型自行选择工具和受控草稿保存。"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from arbiter import Principal, SqliteStore
from arbiter.tokenizer import HeuristicCounter
from bench.scripted_model import ScriptedTransport, ok_response
from ops.application import OpsApplication
from ops.autonomous import AutonomousOpsAgent
from ops.pack import OpsPack
from ops.retrieval import RunbookRead, RunbookRetriever
from rag.chunk import load_chunks
from rag.index import BM25Index

_RUNBOOK = Path(__file__).resolve().parents[1] / "corpus" / "ops_runbook"
_INSTRUCTION = "给 player_001 补发 100 金币，原因：活动结算遗漏"
_QUERY = "补偿金额、单笔上限和每日发放额度"
_REFERENCE = "compensation@v1#amount"


def _tool(name: str, **args: str) -> str:
    return json.dumps({"action": "tool", "tool": name, "args": args}, ensure_ascii=False)


def _draft() -> str:
    return ok_response("compensation", {
        "player_id": "player_001",
        "amount": 100,
        "reason": "活动结算遗漏",
        "citations": [_REFERENCE],
    })


class AutonomousOpsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = self.enterContext(SqliteStore(":memory:"))
        self.operator = Principal("operator_01")
        pack = OpsPack({self.operator.id: "ops"}, {"player_001": 500})
        self.application = OpsApplication(self.store, pack)
        chunks = load_chunks(_RUNBOOK, versions={"compensation": "v1"})
        self.retriever = RunbookRetriever(BM25Index(chunks))

    def _run(self, *responses: str):
        transport = ScriptedTransport(responses)
        agent = AutonomousOpsAgent(self.application, self.retriever, transport, counter=HeuristicCounter())
        reads: list[RunbookRead] = []
        result = agent.run(self.operator, "test-autonomous", _INSTRUCTION, on_runbook=reads.append)
        return result, transport, reads

    def _assert_ledger_unchanged(self, *, drafts: int = 0) -> None:
        self.assertEqual(self.store.event_count(), 0)
        self.assertEqual(self.application.query_player(self.operator, "player_001")["balance"], 500)
        connection = self.store.raw_connection()
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM tickets").fetchone()[0], 0)
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM ops_drafts").fetchone()[0], drafts)

    def test_model_can_search_first_with_its_own_exact_query(self) -> None:
        result, transport, reads = self._run(
            _tool("search_runbook", query=_QUERY),
            _tool("query_player", player_id="player_001"),
            _draft(),
        )
        self.assertEqual(result.status, "draft_ready", result.reason)
        self.assertEqual(result.actions, ("search_runbook", "query_player", "create_draft"))
        self.assertEqual(transport.calls, 3)
        self.assertEqual(len(reads), 1)
        self.assertEqual(reads[0].outcome.call.args["query"], _QUERY)
        self.assertEqual(result.turns[0].arguments, {"query": _QUERY})
        self.assertIn(_REFERENCE, result.turns[-1].delivered_chunk_ids)
        self.assertIn('"balance":500', transport.requests[-1].prompt)
        self._assert_ledger_unchanged(drafts=1)

    def test_premature_draft_never_persists(self) -> None:
        result, transport, reads = self._run(*[_draft() for _ in range(5)])
        self.assertEqual((result.status, result.error_code), ("failed", "round_budget"))
        self.assertEqual([turn.error_code for turn in result.turns], ["tool_prerequisite"] * 5)
        self.assertEqual(transport.calls, 5)
        self.assertEqual(reads, [])
        self._assert_ledger_unchanged()

    def test_out_of_scope_tool_never_executes(self) -> None:
        result, transport, reads = self._run(_tool("approve", ticket_id="fixture-ticket"))
        self.assertEqual((result.status, result.error_code), ("failed", "tool_not_allowed"))
        self.assertEqual(result.turns[0].action, "approve")
        self.assertEqual(transport.calls, 1)
        self.assertEqual(reads, [])
        self._assert_ledger_unchanged()
