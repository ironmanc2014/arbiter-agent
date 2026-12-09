"""M2 的版本化检索、指标与投递绑定。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from arbiter import Principal, SqliteStore
from arbiter.composer import Composer, PromptTemplate
from arbiter.evidence import EvidenceView, ResolvedTask
from arbiter.tokenizer import HeuristicCounter
from eval.ops_rag import score_ranking
from ops.application import OpsApplication, OpsError
from ops.citation import confirmed_delivery
from ops.pack import OpsPack
from ops.retrieval import RunbookRetriever
from rag.chunk import load_chunks
from rag.index import BM25Index


class RetrievalTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(prefix="ops-rag-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        guide = self.root / "quota"
        guide.mkdir()
        (guide / "v1.md").write_text(
            "# 运营规范\n\n## 日累计额度 {#limit}\n\n同一玩家每日最多补发 2000 金币。\n",
            encoding="utf-8",
        )
        (guide / "v2.md").write_text(
            "# 运营规范\n\n## 日累计额度 {#limit}\n\n同一玩家每日最多补发 1800 金币。\n",
            encoding="utf-8",
        )

    def test_chunk_ids_distinguish_versions_and_retrieval_uses_selected_snapshot(self) -> None:
        first, = load_chunks(self.root, versions={"quota": "v1"})
        second, = load_chunks(self.root, versions={"quota": "v2"})
        self.assertEqual((first.chunk_id, second.chunk_id), ("quota@v1#limit", "quota@v2#limit"))
        self.assertNotEqual(first.content_sha, second.content_sha)

        index = BM25Index((first,))
        hit, = index.search("同一玩家每日最多补发多少")
        self.assertEqual(hit.chunk.chunk_id, first.chunk_id)
        self.assertIn("2000 金币", hit.chunk.text)
        self.assertEqual(index.search("uniquenonmatchingquery"), ())

    def test_only_confirmed_chunks_can_support_a_draft(self) -> None:
        chunks = load_chunks(self.root, versions={"quota": "v1"})
        read = RunbookRetriever(BM25Index(chunks)).search("日累计额度", call_index=1, head_seq=0)
        self.assertEqual(read.outcome.event_ids, ())
        principal = Principal("operator")
        session = "ops-demo"
        pack = OpsPack({principal.id: "ops"}, {"player_001": 500})
        with SqliteStore(self.root / "ops.db") as store:
            app = OpsApplication(store, pack)
            task = ResolvedTask("compensation", {"player_id": "player_001"})
            view = EvidenceView.build(store, pack, principal, 0)
            state = app.kernel.state()
            template = PromptTemplate("运营", "", "生成补偿草稿。")
            counter = HeuristicCounter()
            composer = Composer(pack, template, budget=1000, reserve=0, counter=counter)
            full = composer.assemble(task, view, state, tool_results=(read.outcome,))
            self.assertTrue(full.sendable)
            self.assertIn(chunks[0].chunk_id, full.prompt_text)
            self.assertIn(read.outcome.call.index, full.tool_calls_included)
            self.assertEqual(full.evidence_ids, frozenset())
            for response_hash in (None, "stale-prompt"):
                with self.subTest(response_hash=response_hash), self.assertRaises(OpsError):
                    confirmed_delivery(
                        principal, session, full, (read,), response_prompt_sha=response_hash
                    )

            delivery = confirmed_delivery(
                principal, session, full, (read,), response_prompt_sha=full.prompt_sha
            )
            self.assertEqual(delivery.chunks[chunks[0].chunk_id].content_sha, chunks[0].content_sha)
            payload = {
                "player_id": "player_001", "amount": 100,
                "reason": "活动漏发", "citations": [chunks[0].chunk_id],
            }
            draft_id = app.create_draft(principal, session, payload, delivery=delivery)
            self.assertTrue(draft_id)
            self.assertEqual(store.event_count(), 0)

            base = composer.assemble(task, view, state)
            tight = Composer(
                pack, template, budget=base.total_tokens, reserve=0, counter=counter
            ).assemble(task, view, state, tool_results=(read.outcome,))
            self.assertTrue(tight.sendable)
            self.assertEqual(tight.tool_calls_included, frozenset())
            self.assertNotIn(chunks[0].chunk_id, tight.prompt_text)
            cropped = confirmed_delivery(
                principal, session, tight, (read,), response_prompt_sha=tight.prompt_sha
            )
            with self.assertRaises(OpsError) as rejected:
                app.create_draft(principal, session, payload, delivery=cropped)
            self.assertEqual(rejected.exception.code, "invalid_citation")


class MetricTests(unittest.TestCase):
    def test_recall_is_fraction_of_gold_and_mrr_uses_first_relevant_rank(self) -> None:
        ranking = ("a", "gold1", "b", "c", "d", "gold2")
        self.assertEqual(score_ranking(ranking, ("gold1", "gold2")), (0.5, 0.5))
        self.assertEqual(score_ranking(ranking, ("missing",)), (0.0, 0.0))

