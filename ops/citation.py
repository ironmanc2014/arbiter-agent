"""核对当前模型请求可用的规范引用。"""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Mapping, Sequence

from arbiter import Principal
from arbiter.composer import Assembly, _render_tool

from .retrieval import RunbookRead


class OpsError(ValueError):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code


@dataclass(frozen=True, slots=True)
class Citation:
    chunk_id: str
    version: str
    content_sha: str


@dataclass(frozen=True, slots=True)
class DeliveryRecord:
    """服务端为已收到模型响应的请求构造的引用快照。"""

    principal_id: str
    session_id: str
    prompt_sha: str
    chunks: Mapping[str, Citation]

    def __post_init__(self) -> None:
        object.__setattr__(self, "chunks", MappingProxyType(dict(self.chunks)))


def confirmed_delivery(
    principal: Principal,
    session_id: str,
    assembly: Assembly,
    reads: Sequence[RunbookRead],
    *,
    response_prompt_sha: str | None,
) -> DeliveryRecord:
    """将已装入并收到响应的工具段绑定到原始检索元数据。"""
    if not session_id or assembly.principal != principal.id:
        raise OpsError("invalid_citation", "装配记录与当前主体或会话不匹配")
    prompt_sha = assembly.prompt_sha
    if not assembly.sendable or response_prompt_sha != prompt_sha:
        raise OpsError("invalid_citation", "缺少当前装配请求的响应确认")

    indices = [read.outcome.call.index for read in reads]
    if len(set(indices)) != len(indices):
        raise OpsError("invalid_citation", "投递记录中存在重复的工具调用编号")

    citations: dict[str, Citation] = {}
    for read in reads:
        outcome = read.outcome
        index = outcome.call.index
        if index not in assembly.tool_calls_included:
            continue
        segments = [
            segment
            for segment in assembly.segments
            if segment.kind == "optional" and segment.name.startswith(f"read_{index}_")
        ]
        if (
            outcome.status != "ok"
            or outcome.call.tool != "search_runbook"
            or outcome.event_ids
            or outcome.content != read.rendered_chunks
            or len(segments) != 1
            or segments[0].name != f"read_{index}_{outcome.call.path or 'listing'}"
            or segments[0].text != _render_tool(outcome)
        ):
            raise OpsError("invalid_citation", "已装入的工具段与检索记录不匹配")
        for chunk in read.chunks:
            citation = Citation(chunk.chunk_id, chunk.version, chunk.content_sha)
            previous = citations.setdefault(chunk.chunk_id, citation)
            if previous != citation:
                raise OpsError("invalid_citation", "同一 chunk ID 对应不同的版本或内容")

    return DeliveryRecord(principal.id, session_id, prompt_sha, citations)


def validate_citations(
    principal: Principal, session_id: str, references: Any, delivery: DeliveryRecord
) -> list[dict[str, str]]:
    if (
        not session_id
        or not delivery.prompt_sha
        or delivery.principal_id != principal.id
        or delivery.session_id != session_id
    ):
        raise OpsError("invalid_citation", "投递记录与当前主体或会话不匹配")
    if not isinstance(references, list) or not references or any(
        not isinstance(ref, str) or not ref for ref in references
    ):
        raise OpsError("invalid_citation", "应提供至少一个已投递的引用 ID")
    if len(set(references)) != len(references):
        raise OpsError("invalid_citation", "引用 ID 重复")

    citations = []
    for reference in sorted(references):
        chunk = delivery.chunks.get(reference)
        if chunk is None or chunk.chunk_id != reference or not chunk.version or not chunk.content_sha:
            raise OpsError("invalid_citation", "引用不在当前请求的投递记录中")
        citations.append(
            {"chunk_id": chunk.chunk_id, "version": chunk.version, "content_sha": chunk.content_sha}
        )
    return citations
