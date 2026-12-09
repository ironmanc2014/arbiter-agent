"""验证服务选择检索器、向量的增量更新和失败回滚。"""

import sqlite3
import unittest
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np

from ops.retrieval import build_runbook_retriever
from rag.chunk import load_chunks
from rag.hybrid import HybridIndex
from rag.sqlite_vectors import SQLiteHybridIndex


class RecordingEncoder:
    def __init__(self):
        self.documents = []
        self.fail = False

    def encode(self, texts, *, query=False):
        if self.fail:
            raise ValueError("模拟编码失败")
        if not query:
            self.documents.extend(texts)
        vectors = np.array([list(sha256(t.encode()).digest()) for t in texts], dtype=np.float32)
        return vectors / np.linalg.norm(vectors, axis=1, keepdims=True)


class SQLiteVectorTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.runbooks = self.root / "runbooks"
        self.doc = self.runbooks / "approval" / "v1.md"
        self.doc.parent.mkdir(parents=True)
        self.original = "## 审批 {#approve}\n主管审批。\n\n## 撤销 {#cancel}\n撤销操作。\n"
        self.doc.write_text(self.original, encoding="utf8")
        self.path = self.root / "data" / "vectors.sqlite3"
        self.encoder = RecordingEncoder()

    def build(self, signature="model-v1"):
        return SQLiteHybridIndex(
            load_chunks(self.runbooks), self.encoder, path=self.path, signature=signature
        )

    def stored(self, sql):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(sql).fetchall()

    def test_restart_uses_persisted_vectors_and_preserves_exact_ranking(self):
        index = self.build()
        reference = HybridIndex(load_chunks(self.runbooks), RecordingEncoder())
        self.assertEqual(index.search("审批"), reference.rank("审批")["hybrid_rerank"])
        self.encoder.documents.clear()
        self.assertEqual(self.build().search("审批"), index.search("审批"))
        self.assertEqual(self.encoder.documents, [])

    def test_update_add_delete_and_encoder_change(self):
        self.build()
        self.encoder.documents.clear()
        self.doc.write_text(self.original.replace("主管审批。", "异人审批。") + "## 新人 {#new}\n新手册。", encoding="utf8")
        self.build()
        self.assertTrue(any("异人审批" in text for text in self.encoder.documents))
        self.assertTrue(any("新手册" in text for text in self.encoder.documents))
        self.assertFalse(any("撤销操作" in text for text in self.encoder.documents))
        self.doc.write_text("## 新人 {#new}\n新手册。", encoding="utf8")
        index = self.build()
        self.assertEqual([h.chunk.chunk_id for h in index.search("审批")], ["approval@v1#new"])
        self.assertEqual(self.stored("SELECT chunk_id FROM runbook_chunks"), [("approval@v1#new",)])
        self.assertTrue(all("新手册" in t for t, in self.stored("SELECT text FROM runbook_vectors")))
        self.encoder.documents.clear()
        self.build("model-v2")
        self.assertTrue(self.encoder.documents)

    def test_failed_sync_leaves_previous_snapshot_reusable(self):
        expected = self.build().search("审批")
        self.encoder.fail = True
        with self.assertRaisesRegex(ValueError, "模拟编码失败"):
            self.build("model-v2")
        self.encoder.fail = False
        self.encoder.documents.clear()
        self.assertEqual(self.build().search("审批"), expected)
        self.assertEqual(self.encoder.documents, [])

    def test_default_service_retriever_and_invalid_backend(self):
        retriever = build_runbook_retriever(self.runbooks)
        read = retriever.search("审批", call_index=0, head_seq=0)
        self.assertEqual(read.chunks[0].chunk_id, "approval@v1#approve")
        with self.assertRaisesRegex(ValueError, "bm25"):
            build_runbook_retriever(self.runbooks, backend="unknown")
