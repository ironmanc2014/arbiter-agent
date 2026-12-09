import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from arbiter import Principal, SqliteStore
from ops.application import Citation, DeliveryRecord, OpsApplication, OpsError
from ops.pack import OpsPack
from ops.retrieval import RunbookRetriever
from rag.chunk import load_chunks
from rag.index import BM25Index


@unittest.skipUnless(importlib.util.find_spec("langchain"), "install requirements-workflows.txt")
class WorkflowTests(unittest.TestCase):
    def setUp(self):
        from workflows.graph import WorkflowService
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = SqliteStore(Path(temp.name) / "ledger.db")
        self.addCleanup(self.store.close)
        pack = OpsPack({"one": "ops", "two": "ops", "boss": "ops_lead"}, {"player_001": 50})
        self.app = OpsApplication(self.store, pack)
        chunks = load_chunks(Path(__file__).resolve().parents[1] / "corpus" / "ops_runbook")
        retriever = RunbookRetriever(BM25Index(chunks))
        self.reopen = lambda **kw: WorkflowService(Path(temp.name) / "graph.db", self.app, retriever, **kw)
        self.service = self.reopen()
        self.addCleanup(lambda: self.service.close())
        self.owner, self.lead = Principal("one"), Principal("boss")
        c = Citation(chunks[0].chunk_id, chunks[0].version, chunks[0].content_sha)
        self.draft = self.app.create_draft(
            self.owner, "sess", {"player_id": "player_001", "amount": 40, "reason": "延迟",
                                 "citations": [c.chunk_id]},
            delivery=DeliveryRecord("one", "sess", "prompt-sha", {c.chunk_id: c}),
        )

    def test_interrupt_reopen_resume_and_retries(self):
        start = lambda: self.service.start(self.owner, "w1", "compensation", self.draft)
        initial = start()
        self.assertEqual(initial["status"], "pending")
        self.assertEqual(initial["result"]["request"]["amount"], 40)
        self.assertEqual(start(), initial)
        self.assertEqual(self.store.event_count(), 0)
        with self.assertRaises(OpsError):
            self.service.get(Principal("two"), "w1")
        self.service.close()
        self.service = self.reopen()
        with self.assertRaises(OpsError):
            self.service.resume(self.owner, "w1", "approve")
        approved = self.service.resume(self.lead, "w1", "approve")
        self.assertEqual(approved["history"], ["submitter", "approval"])
        self.assertEqual(approved["status"], "accepted")
        self.assertEqual(self.service.resume(self.lead, "w1", "approve"), approved)
        with self.assertRaises(OpsError):
            self.service.resume(self.lead, "w1", "deny")
        self.assertEqual(self.store.event_count(), 1)

    def test_readonly_team_is_private(self):
        result = self.service.start(self.owner, "read1", "review", "补偿 审批")
        self.assertEqual(result["history"], ["researcher", "reviewer"])
        self.assertTrue(result["result"]["sources"])
        with self.assertRaises(OpsError):
            self.service.get(self.lead, "read1")
        self.assertEqual(self.store.event_count(), 0)

    def test_external_approval_and_conflicting_graph_resume(self):
        pending = self.service.start(self.owner, "x", "compensation", self.draft)
        self.app.approve(self.lead, pending["result"]["ticket_id"], "deny", "另一路径")
        with self.assertRaises(OpsError) as error:
            self.service.resume(self.lead, "x", "approve")
        self.assertEqual(error.exception.code, "idempotency_conflict")
        self.assertEqual(self.service.get(self.owner, "x")["result"]["resolution"]["decision"], "deny")
        self.assertEqual(self.store.event_count(), 0)

    def test_committed_submission_can_retry_after_checkpoint_interruption(self):
        original = self.app.submit_draft
        def interrupted(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("process interrupted")

        with patch.object(self.app, "submit_draft", interrupted), self.assertRaises(RuntimeError):
            self.service.start(self.owner, "retry", "compensation", self.draft)
        self.service.close()
        self.service = self.reopen()
        self.assertEqual(self.service.start(self.owner, "retry", "compensation", self.draft)["status"],
                         "pending")
        self.assertEqual(self.store.raw_connection().execute("SELECT COUNT(*) FROM tickets").fetchone()[0], 1)

    def test_host_can_register_a_different_domain_team(self):
        from workflows.graph import WorkflowDefinition
        from workflows.team import Handoff, Role, Team

        team = Team([
            Role("editor", lambda data, tools: Handoff(None, {
                "result": tools["translate"](data["instruction"]),
            }), ("translate",)),
        ], "editor")
        self.service.close()
        self.service = self.reopen(workflows={"translate": WorkflowDefinition(
            team, lambda principal: {"translate": lambda text: f"{principal.id}: {text.upper()}"},
        )})
        result = self.service.start(self.owner, "ext1", "translate", "blue")
        self.assertEqual(result["result"]["result"], "one: BLUE")
        self.assertEqual(result["status"], "completed")

    def test_selected_chat_model_drives_both_review_roles(self):
        import json
        import httpx
        from langchain_openai import ChatOpenAI

        calls = []
        def provider(request):
            body = json.loads(request.content)
            calls.append(body)
            message = {"role": "assistant", "content": "已核对"}
            finish = "stop"
            if len(calls) == 1:
                self.assertEqual(body["tools"][0]["function"]["name"], "search_runbook")
                message["tool_calls"] = [{"type": "function", "id": "r1", "function": {
                    "name": "search_runbook", "arguments": json.dumps({"query": "补偿 审批"}),
                }}]
                finish = "tool_calls"
            return httpx.Response(200, json={"id": "response", "model": "test-selected",
                "object": "chat.completion", "created": 1,
                "choices": [{"index": 0, "message": message, "finish_reason": finish}]})

        with httpx.Client(transport=httpx.MockTransport(provider)) as client:
            model = ChatOpenAI(model="test-selected", api_key="test", http_client=client,
                               base_url="https://test.invalid/v1")
            result = self.service.start(self.owner, "model", "review", "补偿 审批", model=model)
        self.assertEqual([call["model"] for call in calls], ["test-selected"] * 3)
        self.assertNotIn("tools", calls[-1])
        self.assertEqual(result["result"]["answer"], "已核对")
        self.assertTrue(result["result"]["sources"])
