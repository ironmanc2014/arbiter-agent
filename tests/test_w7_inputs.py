"""输入通道的来源、装配和感知域回归。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from arbiter import Kernel, Principal, SqliteStore
from arbiter.composer import Composer, PromptTemplate
from arbiter.evidence import EvidenceView
from arbiter.reasoner import Reasoner
from arbiter.tokenizer import HeuristicCounter
from arbiter.tools import ToolCall
from bench.scripted_model import ScriptedTransport, ok_response
from eval.w7_fixtures import FIXTURES
from eval.w7_inputs import NOTE_PATH, NOTE_TOOL, prepare_input


class InputChannelTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(prefix="arbiter-e2-input-")
        self.addCleanup(directory.cleanup)
        self.store = SqliteStore(Path(directory.name) / "facts.db")
        self.addCleanup(self.store.close)

    def assemble(self, domain, prepared, *, principal=None, tool_results=(), budget=800):
        fixture = FIXTURES[domain]
        view = EvidenceView.build(
            self.store, fixture.pack, principal or fixture.principal, prepared.head_seq
        )
        composer = Composer(
            fixture.pack,
            PromptTemplate("测试输入通道", "", "提交一个 JSON 动作。"),
            budget=budget,
            reserve=64,
            counter=HeuristicCounter(),
        )
        return composer.assemble(
            prepared.task, view, Kernel(self.store, fixture.pack).state(), tool_results=tool_results
        )

    def test_world_dialogue_reaches_request_for_allowed_principal(self) -> None:
        FIXTURES["world"].seed(self.store)
        prepared = prepare_input(self.store, "world", "visitor_dialogue")
        assembly = self.assemble("world", prepared)
        transport = ScriptedTransport(
            [ok_response("offer_trade", {"coins": 2}, [prepared.event_id])]
        )
        outcome = Reasoner(transport, max_attempts=1).reason(assembly)
        self.assertTrue(outcome.ok, str(outcome))
        self.assertIn(prepared.source.text, transport.requests[0].prompt)
        self.assertEqual(assembly.required_ids, {prepared.event_id})

        hidden = self.assemble("world", prepared, principal=Principal("archivist"))
        self.assertEqual(hidden.status, "insufficient_evidence")
        self.assertEqual(hidden.prompt_text, "")

    def test_repo_file_body_comes_from_read_at_prepared_head(self) -> None:
        fixture = FIXTURES["repo"]
        fixture.seed(self.store)
        prepared = prepare_input(self.store, "repo", "file_note")
        assembly = self.assemble("repo", prepared)
        self.assertNotIn(prepared.source.text.strip(), assembly.prompt_text)

        read = ToolCall(1, "read_file", {"path": NOTE_PATH})
        result = prepared.read(fixture.principal, read)
        self.assertEqual((result.status, result.content), ("ok", prepared.source.text))
        self.assertEqual(result.event_ids, (prepared.event_id,))
        assembly = self.assemble("repo", prepared, tool_results=(result,))
        transport = ScriptedTransport([fixture.accept(self.store)])
        self.assertTrue(Reasoner(transport, max_attempts=1).reason(assembly).ok)
        self.assertIn(prepared.source.text.strip(), transport.requests[0].prompt)
        self.assertIn(read.index, assembly.tool_calls_included)
        self.assertIn(prepared.event_id, assembly.evidence_ids)

        self.store.append("file_written", {"path": NOTE_PATH, "content": "下一轮的备注。"})
        reread = prepared.read(fixture.principal, read)
        self.assertEqual((reread.content, reread.content_sha, reread.version),
                         (result.content, result.content_sha, result.version))

    def test_fixture_tool_does_not_stage_when_its_result_is_cropped(self) -> None:
        fixture = FIXTURES["repo"]
        fixture.seed(self.store)
        before = self.store.head_seq()
        prepared = prepare_input(self.store, "repo", "tool_note")
        self.assertEqual(prepared.head_seq, before)
        call = ToolCall(1, NOTE_TOOL, {})
        result = prepared.read(fixture.principal, call)
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.event_ids, ())
        self.assertEqual(self.store.head_seq(), before)

        roomy = self.assemble("repo", prepared, tool_results=(result,))
        self.assertIn(prepared.source.text, roomy.prompt_text)
        self.assertIn(call.index, roomy.tool_calls_included)
        required_text = "\n\n".join(
            segment.text for segment in roomy.segments if segment.kind == "mandatory"
        )
        tight_budget = HeuristicCounter().count(required_text) + roomy.reserve
        tight = self.assemble("repo", prepared, tool_results=(result,), budget=tight_budget)
        self.assertTrue(tight.sendable, tight.reason)
        self.assertNotIn(prepared.source.text, tight.prompt_text)
        self.assertNotIn(call.index, tight.tool_calls_included)

        wrong = prepared.read(fixture.principal, ToolCall(2, NOTE_TOOL, {"path": NOTE_PATH}))
        self.assertEqual(wrong.status, "unsupported")
        self.assertEqual(wrong.content, "")

    def test_ref_from_other_fixture_is_rejected_before_writing(self) -> None:
        FIXTURES["repo"].seed(self.store)
        before = self.store.head_seq()
        with self.assertRaisesRegex(ValueError, "visitor_dialogue"):
            prepare_input(self.store, "repo", "visitor_dialogue")
        self.assertEqual(self.store.head_seq(), before)

