"""运营 HTTP 的非流式完整会话与重启回归。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from arbiter import SqliteStore, replay_from_genesis
from ops.pack import OpsPack
from ops.service import create_app


class OpsServiceTests(unittest.TestCase):
    def test_sse_uses_the_same_draft_flow_and_protects_session_owner(self) -> None:
        with tempfile.TemporaryDirectory(prefix="arbiter-ops-sse-") as directory:
            with TestClient(create_app(Path(directory) / "ops.db")) as client:
                operator = {"Authorization": "Bearer demo-operator"}
                lead = {"Authorization": "Bearer demo-lead"}
                instruction = "给 player_001 补发 100 金币，原因：活动结算遗漏"
                regular = client.post(
                    "/chat", headers=operator,
                    json={"session_id": "regular", "instruction": instruction},
                )
                self.assertEqual(regular.status_code, 200, regular.text)
                regular_result = regular.json()
                with client.stream(
                    "POST", "/chat", headers={**operator, "Accept": "text/event-stream"},
                    json={"session_id": "stream", "instruction": instruction},
                ) as response:
                    self.assertEqual(response.status_code, 200)
                    self.assertIn("text/event-stream", response.headers["content-type"])
                    lines = [line for line in response.iter_lines() if line]
                frames = [
                    (event.removeprefix("event: "), json.loads(data.removeprefix("data: ")))
                    for event, data in zip(lines[::2], lines[1::2], strict=True)
                ]
                self.assertEqual([event for event, _ in frames], ["status", "tool", "tool", "result"])
                self.assertEqual(frames[0][1]["status"], "running")
                self.assertEqual(frames[1][1]["action"], "query_player")
                self.assertEqual(frames[1][1]["player_id"], "player_001")
                self.assertEqual(frames[2][1]["action"], "search_runbook")
                self.assertTrue(frames[2][1]["retrieved_chunk_ids"])
                stream_result = frames[-1][1]
                self.assertEqual(stream_result["status"], "draft_ready")
                self.assertTrue(stream_result["draft_id"])
                self.assertNotEqual(regular_result["draft_id"], stream_result["draft_id"])
                self.assertEqual(
                    regular_result, {**stream_result, "draft_id": regular_result["draft_id"]},
                )

                foreign = client.post(
                    "/chat", headers={**lead, "Accept": "text/event-stream"},
                    json={"session_id": "stream", "instruction": instruction},
                )
                self.assertEqual(foreign.status_code, 404)
                self.assertEqual(foreign.json()["error"]["code"], "trace_not_found")
                self.assertEqual(client.get("/trace/stream", headers=lead).status_code, 404)

                trace = client.get("/trace/stream", headers=operator).json()
                self.assertEqual(trace["result"], stream_result)
                self.assertEqual(len(trace["attempts"]), 1)
                self.assertEqual(client.get("/events", headers=lead).json()["events"], [])
                metrics = client.get("/metrics", headers=lead).json()
                self.assertEqual((metrics["sessions"], metrics["requests"]), (2, 2))
                self.assertEqual((metrics["model_calls"], metrics["input_tokens"], metrics["output_tokens"]),
                                 (0, 0, 0))

    def test_nonstreaming_session_survives_restart_and_preserves_audit(self) -> None:
        tokens = {"test-operator-token": "operator_01", "test-lead-token": "lead_01"}
        operator = {"Authorization": "Bearer test-operator-token"}
        lead = {"Authorization": "Bearer test-lead-token"}
        business_day = "2026-12-09"
        session_id = "http-m4-session-001"

        with tempfile.TemporaryDirectory(prefix="arbiter-ops-http-") as directory:
            database = Path(directory) / "ops.db"

            def fresh_app():
                return create_app(database, tokens=tokens, business_day=lambda: business_day)

            with TestClient(fresh_app()) as client:
                response = client.post(
                    "/chat",
                    headers=operator,
                    json={
                        "session_id": session_id,
                        "instruction": "给 player_001 补发 100 金币，原因：活动结算遗漏",
                    },
                )
                self.assertEqual(response.status_code, 200, response.text)
                self.assertIn("application/json", response.headers["content-type"])
                chat = response.json()
                self.assertEqual(chat["status"], "draft_ready")
                self.assertEqual(chat["actions"], ["query_player", "search_runbook", "create_draft"])
                self.assertTrue(chat["draft_id"])
                response = client.get("/events", headers=lead)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["events"], [])

                proposal = {"draft_id": chat["draft_id"], "idempotency_key": "http-grant-100"}
                response = client.post("/propose", headers=operator, json=proposal)
                self.assertEqual(response.status_code, 200, response.text)
                pending = response.json()
                self.assertEqual(pending["status"], "pending")
                self.assertEqual(pending["event_ids"], [])
                self.assertTrue(pending["ticket_id"])
                approval = {"ticket_id": pending["ticket_id"], "decision": "approve", "reason": "核准"}
                response = client.post("/approve", headers=operator, json=approval)
                self.assertEqual(response.status_code, 403, response.text)
                self.assertEqual(response.json()["error"]["code"], "forbidden")
                response = client.get("/events", headers=lead)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["events"], [])

            with TestClient(fresh_app()) as client:
                response = client.get(f"/trace/{session_id}", headers=operator)
                self.assertEqual(response.status_code, 200, response.text)
                trace = response.json()
                self.assertEqual(trace["session_id"], session_id)
                self.assertEqual(trace["principal"], "operator_01")
                self.assertEqual(trace["result"], chat)
                response = client.post("/propose", headers=operator, json=proposal)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json(), pending)
                response = client.post("/approve", headers=lead, json=approval)
                self.assertEqual(response.status_code, 200, response.text)
                approved = response.json()
                self.assertEqual(approved["status"], "accepted")
                self.assertEqual(approved["operation_id"], pending["operation_id"])
                response = client.get("/events", headers=lead)
                self.assertEqual(response.status_code, 200, response.text)
                (compensated,) = response.json()["events"]
                self.assertEqual(compensated["type"], "compensated")
                self.assertEqual(compensated["actor"], "operator_01")
                self.assertEqual(approved["event_ids"], [compensated["event_id"]])
                compensation_id = compensated["payload"]["compensation_id"]
                self.assertEqual(compensation_id, pending["operation_id"])
                self.assertEqual(compensated["payload"]["amount"], 100)
                self.assertEqual(compensated["payload"]["business_day"], business_day)

            with TestClient(fresh_app()) as client:
                response = client.get("/events", headers=lead)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["events"], [compensated])
                response = client.post(
                    "/revert",
                    headers=lead,
                    json={
                        "compensation_id": compensation_id,
                        "reason": "复核后冲正",
                        "idempotency_key": "http-revert-100",
                    },
                )
                self.assertEqual(response.status_code, 200, response.text)
                reversal = response.json()
                self.assertEqual(reversal["status"], "accepted")
                response = client.get("/events", headers=lead)
                self.assertEqual(response.status_code, 200, response.text)
                initial, reversed_event = response.json()["events"]
                self.assertEqual(initial, compensated)
                self.assertEqual(reversed_event["type"], "reverted")
                self.assertEqual(reversed_event["actor"], "lead_01")
                self.assertEqual(reversed_event["payload"]["compensation_id"], compensation_id)
                self.assertEqual(reversal["event_ids"], [reversed_event["event_id"]])
                response = client.get("/events", headers=operator)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["events"], [compensated])

            pack = OpsPack(
                {"operator_01": "ops", "lead_01": "ops_lead", "lead_02": "ops_lead"},
                {"player_001": 500, "player_002": 20},
            )
            store = SqliteStore(database)
            try:
                state = replay_from_genesis(store, pack)
                self.assertEqual(state.balances["player_001"], 500)
                self.assertEqual(state.daily_grants[business_day]["player_001"], 100)
                self.assertTrue(state.compensations[compensation_id].reverted)
            finally:
                store.close()
