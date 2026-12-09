"""为小型规范库持久化向量，用现有 HybridIndex 做精确检索和重排。"""

from __future__ import annotations

import json
import argparse
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path

import numpy as np

from .chunk import Chunk
from .dense import BGEEncoder, MODEL_REVISION
from .hybrid import Encoder, HybridIndex
from .index import SearchHit


def bge_signature(encoder: BGEEncoder) -> str:
    """编码实现、权重、分词器或运行时改变时，废弃旧向量。"""
    return json.dumps({
        "revision": MODEL_REVISION,
        "files": encoder.artifact_hashes,
        "implementation": sha256(Path(__file__).with_name("dense.py").read_bytes()).hexdigest(),
        "runtime": encoder.runtime_version,
        "tokenizers": version("tokenizers"),
    }, sort_keys=True)


class _DocumentVectors:
    def __init__(self, encoder: Encoder, db: sqlite3.Connection) -> None:
        self.encoder = encoder
        self.db = db

    def encode(self, texts: Sequence[str], *, query: bool = False) -> np.ndarray:
        if query:
            # 查询随请求编码。建库事务和连接在启动后已关闭。
            return self.encoder.encode(texts, query=True)

        cached: dict[str, np.ndarray] = {}
        missing = []
        for text in dict.fromkeys(texts):
            row = self.db.execute("SELECT vector FROM runbook_vectors WHERE text = ?", (text,)).fetchone()
            if row is None:
                missing.append(text)
            else:
                cached[text] = np.frombuffer(row[0], dtype="<f4")
        if missing:
            vectors = self.encoder.encode(missing)
            if vectors.ndim != 2 or not vectors.shape[1] or not np.isfinite(vectors).all():
                raise ValueError("编码器返回了无效向量")
            for text, vector in zip(missing, vectors, strict=True):
                cached[text] = vector
                self.db.execute(
                    "INSERT INTO runbook_vectors VALUES (?, ?)", (text, vector.astype("<f4").tobytes())
                )
        self.db.executemany("INSERT OR IGNORE INTO active_text VALUES (?)", ((text,) for text in cached))
        return np.stack([cached[text] for text in texts])


class SQLiteHybridIndex:
    """按规范快照同步磁盘向量，在内存中对文档做余弦检索。"""

    def __init__(
        self, chunks: Sequence[Chunk], encoder: Encoder, *, path: Path, signature: str,
    ) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=60)) as db, db:
            # 串行化不同进程的建库，失败回滚到完整的上一次快照。
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS runbook_encoder (signature TEXT PRIMARY KEY)")
            db.execute("CREATE TABLE IF NOT EXISTS runbook_vectors (text TEXT PRIMARY KEY, vector BLOB NOT NULL)")
            db.execute("""CREATE TABLE IF NOT EXISTS runbook_chunks (
                chunk_id TEXT PRIMARY KEY, doc_id TEXT NOT NULL, version TEXT NOT NULL,
                content_sha TEXT NOT NULL, text TEXT NOT NULL REFERENCES runbook_vectors(text)
            )""")
            db.execute("CREATE TEMP TABLE active_text (text TEXT PRIMARY KEY)")
            previous = db.execute("SELECT signature FROM runbook_encoder").fetchone()
            db.execute("DELETE FROM runbook_chunks")
            if previous != (signature,):
                db.execute("DELETE FROM runbook_vectors")
                db.execute("DELETE FROM runbook_encoder")
                db.execute("INSERT INTO runbook_encoder VALUES (?)", (signature,))

            self._index = HybridIndex(chunks, _DocumentVectors(encoder, db))
            db.executemany(
                "INSERT INTO runbook_chunks VALUES (?, ?, ?, ?, ?)",
                ((c.chunk_id, c.doc_id, c.version, c.content_sha, c.text) for c in chunks),
            )
            db.execute("DELETE FROM runbook_vectors WHERE text NOT IN (SELECT text FROM active_text)")

    def search(self, query: str, *, limit: int = 5) -> tuple[SearchHit, ...]:
        if limit < 0:
            raise ValueError("检索条数必须大于等于零")
        return self._index.rank(query)["hybrid_rerank"][:limit]


def main() -> None:
    from .chunk import load_chunks
    from .dense import default_model_dir

    parser = argparse.ArgumentParser(description="同步 SQLite 规范向量库并检索")
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--runbooks", type=Path, default=Path(__file__).resolve().parents[1] / "corpus/ops_runbook")
    parser.add_argument("--model-dir", type=Path, default=default_model_dir())
    parser.add_argument("--query")
    args = parser.parse_args()
    chunks = load_chunks(args.runbooks)
    encoder = BGEEncoder(args.model_dir)
    index = SQLiteHybridIndex(chunks, encoder, path=args.db, signature=bge_signature(encoder))
    print(f"已同步 {len(chunks)} 个规范片段至 {args.db}")
    if args.query:
        for hit in index.search(args.query):
            print(f"{hit.score:.4f}  {hit.chunk.chunk_id}  {hit.chunk.heading}")


if __name__ == "__main__":
    main()
