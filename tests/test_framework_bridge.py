"""桥接层：两种接法都要能用，且拒稿观测不能被压成布尔值。

没有装 LangChain 也能测——桥接层只依赖 `.invoke(prompt)` 这个形状。
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from arbiter import Kernel, Principal, SqliteStore
from arbiter.reasoner import ModelRequest
from bench.framework_bridge import (
    PROPOSE_TOOL_SCHEMA,
    ChatModelTransport,
    observe,
    propose,
)
from packs import world


class _Message:
    """模拟 LangChain 的 AIMessage：正文在 `.content`。"""

    def __init__(self, content: str) -> None:
        self.content = content


class _FakeChat:
    def __init__(self, result) -> None:
        self.result = result
        self.prompts: list[str] = []

    def invoke(self, prompt: str):
        self.prompts.append(prompt)
        return self.result


class ChatModelTransportTests(unittest.TestCase):
    def _request(self) -> ModelRequest:
        return ModelRequest(prompt="给我一个 JSON", prompt_sha="sha256:v1:x", attempt=1)

    def test_message_object_is_unwrapped(self) -> None:
        chat = _FakeChat(_Message('{"ok": true}'))
        self.assertEqual(ChatModelTransport(chat).complete(self._request()), '{"ok": true}')
        self.assertEqual(chat.prompts, ["给我一个 JSON"])

    def test_plain_string_is_accepted(self) -> None:
        self.assertEqual(
            ChatModelTransport(_FakeChat('{"ok": true}')).complete(self._request()), '{"ok": true}'
        )

    def test_unknown_shape_fails_loudly(self) -> None:
        """接错了要立刻报错，不能返回空串——空串会被记成 bad_json，怪到模型头上。"""
        with self.assertRaises(TypeError):
            ChatModelTransport(_FakeChat(object())).complete(self._request())


class ProposeToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = SqliteStore(Path(self._tmp.name) / "world.db")
        self.store.append(
            "dialogue_turn",
            {"text": "访客询问能否用两枚金币换钥匙。", "audience": ("keeper", "visitor")},
        )
        self.kernel = Kernel(self.store, world)
        self.dialogue = self.store.events()[0].event_id

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_accepted_observation(self) -> None:
        result = propose(
            self.kernel,
            Principal("keeper"),
            type="offer_trade",
            payload={"coins": 2},
            evidence=[self.dialogue],
        )
        self.assertEqual(result["decision"], "accepted")
        self.assertEqual(self.kernel.state().key_owner, "visitor")

    def test_rejection_carries_the_rule_not_just_a_boolean(self) -> None:
        """B 接法的价值全在这里：拒稿要能告诉 agent 下一步改什么。"""
        result = propose(
            self.kernel,
            Principal("visitor"),  # 无权限
            type="offer_trade",
            payload={"coins": 2},
            evidence=[self.dialogue],
        )
        self.assertEqual(result["decision"], "rejected")
        self.assertEqual(result["layer"], "s1")
        self.assertIn("无权", result["reason"], "拒稿理由必须可执行，不能只说不行")

    def test_no_fact_is_written_on_rejection(self) -> None:
        before = self.store.event_count()
        propose(
            self.kernel,
            Principal("visitor"),
            type="offer_trade",
            payload={"coins": 2},
            evidence=[self.dialogue],
        )
        self.assertEqual(self.store.event_count(), before)

    def test_two_distinct_calls_get_different_proposal_ids(self):
        for _ in range(2):
            result = propose(self.kernel, Principal("visitor"), type="offer_trade",
                             payload={"coins": 2}, evidence=[self.dialogue])
            self.assertEqual(result["layer"], "s1")
        self.assertEqual(self.store.raw_connection().execute(
            "SELECT COUNT(DISTINCT proposal_id) FROM proposals").fetchone()[0], 2)

    def test_schema_tells_the_agent_not_to_resend_identical_content(self) -> None:
        text = PROPOSE_TOOL_SCHEMA["description"]
        self.assertIn("reason", text)
        self.assertIn("重复", text)


class ObserveTests(unittest.TestCase):
    def test_pending_preserves_the_ticket(self):
        from arbiter.models import Verdict
        result = observe(Verdict("pending", "s4a", "等待审批", "p1", ticket_id="t1"))
        self.assertEqual((result["decision"], result["ticket_id"]), ("pending", "t1"))

    def test_none_verdict_is_not_silently_accepted(self) -> None:
        self.assertEqual(observe(None)["decision"], "rejected")

    def test_accepted_has_empty_reason(self) -> None:
        class _V:
            accepted = True
            layer = ""
            reason = ""

        self.assertEqual(observe(_V())["decision"], "accepted")


if __name__ == "__main__":
    unittest.main()
