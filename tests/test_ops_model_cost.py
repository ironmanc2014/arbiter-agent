"""模型请求失败时也保留尝试次数和端点已报告用量。"""

from __future__ import annotations

import json
import unittest

import httpx
from openai import OpenAI

from arbiter import SqliteStore
from eval.ops_model_cost import MeteredChat, run_session


class OpsModelCostTests(unittest.TestCase):
    def test_failed_attempts_and_usage_survive_completed_session(self) -> None:
        responses = iter([
            None,
            ('{"action":"tool","tool":"query_player","args":{"player_id":"player_001"}}', (50, 10)),
            ("{invalid", (51, 3)),
            ('{"action":"tool","tool":"search_runbook","args":{"query":"补偿 审批"}}', (51, 12)),
            (json.dumps({
                "type": "compensation",
                "payload": {
                    "player_id": "player_001", "amount": 1, "reason": "活动结算遗漏",
                    "citations": ["approval@v1#separate-approver"],
                },
                "evidence": [],
            }, ensure_ascii=False), (100, 35)),
        ])

        def endpoint(_request: httpx.Request) -> httpx.Response:
            fixture = next(responses)
            if fixture is None:
                raise httpx.ReadTimeout("测试超时")
            content, (inputs, outputs) = fixture
            return httpx.Response(200, json={
                "model": "test-model",
                "choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": inputs, "completion_tokens": outputs},
            })

        with (
            OpenAI(
                api_key="local", base_url="http://localhost/v1", max_retries=0,
                http_client=httpx.Client(transport=httpx.MockTransport(endpoint)),
            ) as client,
            SqliteStore(":memory:") as store,
        ):
            result = run_session(store, MeteredChat(client, "test-model"))

        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["events"], ["compensated", "reverted"])
        self.assertEqual(result["model_calls"], 5)
        self.assertEqual(result["model_retries"], 2)
        self.assertEqual(result["calls_with_usage"], 4)
        self.assertEqual(result["input_tokens"], 252)
        self.assertEqual(result["output_tokens"], 60)
        self.assertEqual(result["calls"][0]["status"], "timeout")
        self.assertIsNone(result["calls"][0]["input_tokens"])
        self.assertEqual(result["calls"][2]["output_tokens"], 3)
