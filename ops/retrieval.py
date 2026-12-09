"""把检索结果装配为运营规范读取记录。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Mapping, Protocol

from arbiter.canonical import sha256_hex
from arbiter.tools import ToolCall, ToolOutcome

if TYPE_CHECKING:
    from rag.chunk import Chunk
    from rag.index import SearchHit


class RunbookIndex(Protocol):
    def search(self, query: str, *, limit: int = 5) -> tuple[SearchHit, ...]: ...


def build_runbook_retriever(
    root: Path, *, versions: Mapping[str, str] | None = None, backend: str = "bm25",
    vector_db: Path | None = None, model_dir: Path | None = None,
) -> RunbookRetriever:
    """选择 BM25 或用 SQLite 向量库的 BGE 混合重排。"""
    from rag.chunk import load_chunks
    from rag.index import BM25Index

    chunks = load_chunks(root, versions=versions)
    if backend == "bm25":
        return RunbookRetriever(BM25Index(chunks))
    if backend != "hybrid":
        raise ValueError("OPS_RETRIEVAL_BACKEND 只支持 bm25 或 hybrid")
    if vector_db is None:
        raise ValueError("混合检索需要 SQLite 向量库路径")

    from rag.dense import BGEEncoder, default_model_dir
    from rag.sqlite_vectors import SQLiteHybridIndex, bge_signature

    encoder = BGEEncoder(model_dir or default_model_dir())
    return RunbookRetriever(SQLiteHybridIndex(
        chunks, encoder, path=vector_db, signature=bge_signature(encoder),
    ))


def _render_chunks(chunks: tuple[Chunk, ...]) -> str:
    return "\n\n".join(f"[{chunk.chunk_id}]\n{chunk.text}" for chunk in chunks) or "未找到相关运营规范。"


@dataclass(frozen=True, slots=True)
class RunbookRead:
    outcome: ToolOutcome
    chunks: tuple[Chunk, ...]

    @property
    def rendered_chunks(self) -> str:
        return _render_chunks(self.chunks)


class RunbookRetriever:
    def __init__(self, index: RunbookIndex) -> None:
        self.index = index

    def search(
        self, query: str, *, call_index: int, head_seq: int, limit: int = 5
    ) -> RunbookRead:
        if type(call_index) is not int or call_index < 0:
            raise ValueError("工具调用编号必须是非负整数")
        if type(head_seq) is not int or head_seq < 0:
            raise ValueError("日志序号必须是非负整数")
        chunks = tuple(hit.chunk for hit in self.index.search(query, limit=limit))
        content = _render_chunks(chunks)
        outcome = ToolOutcome(
            call=ToolCall(call_index, "search_runbook", MappingProxyType({"query": query})),
            status="ok",
            version=head_seq,
            content=content,
            content_sha=f"sha256:v1:{sha256_hex(content.encode('utf-8'))}",
            event_ids=(),
        )
        return RunbookRead(outcome, chunks)
