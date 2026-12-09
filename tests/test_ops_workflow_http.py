import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from ops.service import create_app


class WorkflowHTTPTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.db = Path(directory) / "ops.db"
        self.enterContext(patch.dict(os.environ, {
            "OPS_TOKENS_JSON": json.dumps({"fixture-op": "operator_01", "fixture-lead": "lead_01"}),
            "ARBITER_DEFAULT_MODEL": "demo", "ARBITER_MODELS_JSON": "{}",
        }))
        self.operator = {"Authorization": "Bearer fixture-op"}
        self.lead = {"Authorization": "Bearer fixture-lead"}

    def test_server_login_configuration_and_player_lookup(self):
        with TestClient(create_app(self.db)) as api:
            self.assertEqual(api.get("/settings").json(), {"demo_login": False})
            self.assertEqual(api.get("/account", headers={"Authorization": "Bearer demo-operator"}).status_code, 401)
            self.assertEqual(api.get("/account", headers=self.operator).json(), {"id": "operator_01", "role": "ops"})
            self.assertEqual(api.get("/account", headers=self.lead).json()["role"], "ops_lead")
            self.assertEqual(api.get("/players/player_001", headers=self.operator).json()["balance"], 500)
            self.assertEqual(api.get("/players/missing", headers=self.operator).status_code, 404)

    @unittest.skipUnless(importlib.util.find_spec("langgraph"), "install requirements-workflows.txt")
    def test_checkpoints_survive_service_restart_and_approve_only_once(self):
        with TestClient(create_app(self.db)) as api:
            review = {"workflow_id": "review", "kind": "review", "instruction": "补偿金额上限"}
            result = api.post("/workflows", headers=self.operator, json=review)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()["history"], ["researcher", "reviewer"])
            self.assertTrue(result.json()["result"]["sources"])
            self.assertEqual(api.get("/workflows/review", headers=self.lead).status_code, 404)
            draft = api.post("/chat", headers=self.operator, json={
                "session_id": "draft", "instruction": "给 player_001 补发 1 金币，原因：活动结算遗漏",
            }).json()
            grant = {"workflow_id": "grant", "kind": "compensation", "instruction": draft["draft_id"]}
            pending = api.post("/workflows", headers=self.operator, json=grant)
            self.assertEqual(pending.status_code, 200, pending.text)
            self.assertEqual(pending.json()["status"], "pending")
        with TestClient(create_app(self.db)) as api:
            self.assertEqual(api.get("/workflows/grant", headers=self.lead).json(), pending.json())
            route = "/workflows/grant/resume"
            approve = {"decision": "approve", "reason": "已核准"}
            self.assertEqual(api.post(route, headers=self.operator, json=approve).status_code, 403)
            accepted = api.post(route, headers=self.lead, json=approve)
            self.assertEqual(accepted.status_code, 200, accepted.text)
            self.assertEqual(accepted.json()["status"], "accepted")
            self.assertEqual(api.post(route, headers=self.lead, json=approve).json(), accepted.json())
            self.assertEqual(api.get("/players/player_001", headers=self.operator).json()["balance"], 501)
