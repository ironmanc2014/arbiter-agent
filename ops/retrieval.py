"""把检索结果装配为运营规范读取记录。"""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Protocol

from arbiter.canonical import sha256_hex
from arbiter.tools import ToolCall, ToolOutcome

if TYPE_CHECKING:
    from rag.chunk import Chunk
    from rag.index import SearchHit


class RunbookIndex(Protocol):
    def search(self, query: str, *, limit: int = 5) -> tuple[SearchHit, ...]: ...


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
