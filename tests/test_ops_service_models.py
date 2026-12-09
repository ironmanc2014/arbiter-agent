"""通过真实的 SDK HTTP 请求核对模型选择、回合记录及审批前的写入边界。"""

import json
import os
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import patch

from fastapi.testclient import TestClient

from ops.service import create_app


class ServiceModelTests(unittest.TestCase):
    def test_configured_models_and_demo_share_the_draft_contract(self) -> None:
        calls = []
        instruction = "给 player_001 补发 1 金币，原因：活动结算遗漏"
        operator = {"Authorization": "Bearer demo-operator"}
        evidence = "approval@v1#separate-approver"
        actions = [
            {"action": "tool", "tool": "search_runbook", "args": {"query": "补偿 审批"}},
            {"action": "tool", "tool": "query_player", "args": {"player_id": "player_001"}},
            {"type": "compensation", "payload": {
                "player_id": "player_001", "amount": 1, "reason": "活动结算遗漏",
                "citations": [evidence],
            }, "evidence": []},
        ]

        class Provider(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                calls.append((self.path, self.headers["Authorization"], request["model"]))
                if request["model"] == "unavailable":
                    self.send_error(503)
                    return
                action = actions[(len(calls) - 1) % len(actions)]
                body = json.dumps({
                    "model": request["model"],
                    "choices": [{"message": {"content": json.dumps(action)}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 3},
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as provider, tempfile.TemporaryDirectory() as tmp:
            thread = Thread(target=provider.serve_forever, daemon=True)
            thread.start()
            endpoint = {
                "base_url": f"http://127.0.0.1:{provider.server_port}/v1", "api_key_env": "TEST_OPS_MODEL_KEY"
            }
            env = {
                "TEST_OPS_MODEL_KEY": "fixture-secret", "ARBITER_DEFAULT_MODEL": "local",
                "ARBITER_MODELS_JSON": json.dumps({
                    "local": {**endpoint, "model": "first-model"},
                    "second": {**endpoint, "model": "second-model"},
                    "down": {**endpoint, "model": "unavailable"},
                }),
            }
            try:
                with patch.dict(os.environ, env), TestClient(create_app(Path(tmp) / "db")) as api:
                    self.assertEqual(api.get("/models").status_code, 401)
                    catalog = api.get("/models", headers=operator)
                    self.assertEqual(catalog.json()["default"], "local")
                    self.assertEqual([m["id"] for m in catalog.json()["models"]], ["demo", "local", "second", "down"])
                    self.assertNotIn("fixture-secret", catalog.text)
                    self.assertNotIn("base_url", catalog.text)
                    request = {"session_id": "choose-model", "instruction": instruction}
                    self.assertEqual(api.post("/chat", headers=operator, json={**request, "model": "missing"}).status_code, 400)
                    for alias, model in (("local", "first-model"), ("second", "second-model")):
                        response = api.post("/chat", headers=operator, json=(
                            request if alias == "local" else {**request, "model": alias}
                        ))
                        self.assertEqual(response.status_code, 200, response.text)
                        result = response.json()
                        self.assertEqual(result["status"], "draft_ready", result)
                        self.assertEqual(result["model"], alias)
                        self.assertEqual(result["actions"], ["search_runbook", "query_player", "create_draft"])
                        self.assertEqual(result["retrievals"][0]["query"], "补偿 审批")
                        chunks = {chunk["chunk_id"]: chunk for chunk in result["retrievals"][0]["chunks"]}
                        self.assertTrue(chunks[evidence]["text"] and chunks[evidence]["content_sha"])
                        self.assertIn(evidence, result["delivered_chunk_ids"])
                        self.assertEqual(calls[-3:], [("/v1/chat/completions", "Bearer fixture-secret", model)] * 3)
                        trace = api.get("/trace/choose-model", headers=operator).json()
                        self.assertEqual(trace["model_calls"], 3)
                        self.assertEqual(trace["usage"]["output_tokens"], 9)
                    result = api.post("/chat", headers=operator, json={**request, "model": "demo"}).json()
                    self.assertEqual((result["model_mode"], len(calls)), ("scripted", 6))
                    result = api.post("/chat", headers=operator, json={**request, "model": "down"}).json()
                    self.assertEqual(result["status"], "failed")
                    trace = api.get("/trace/choose-model", headers=operator).json()
                    self.assertGreater(trace["model_calls"], 0)
                    self.assertIsNone(trace["usage"])
                    self.assertEqual(trace["result"]["model_usage"]["calls"][0]["status"], "http_503")
                    self.assertEqual(api.get("/events", headers=operator).json()["events"], [])
            finally:
                provider.shutdown()
                thread.join()
