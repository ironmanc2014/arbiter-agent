"""M6 多 Agent 对照中的只读引用选择。"""

from __future__ import annotations

import json
from time import perf_counter

from arbiter.canonical import canon_text, sha256_hex
from arbiter.reasoner import ModelRequest, ModelTransport, TransportFailure, TransportTimeout
from arbiter.tokenizer import Counter, HeuristicCounter
from ops.retrieval import RunbookRead

_MAX_CHUNKS = 5
_MAX_CITATIONS = 3


class EvidenceAdvisor:
    """从同一次读取的规范片段中挑选可供草稿参考的引用。"""

    def __init__(
        self,
        transport: ModelTransport,
        *,
        counter: Counter | None = None,
        budget: int = 4096,
        reserve: int = 256,
    ) -> None:
        if not 0 <= reserve < budget:
            raise ValueError("reserve 必须为非负数且小于 budget")
        self.transport = transport
        self.counter = counter if counter is not None else HeuristicCounter()
        self.budget = budget
        self.reserve = reserve
        self.status = "not_run"
        self.selected_ids: tuple[str, ...] = ()
        self.latency_ms = 0.0
        self.request_key: str | None = None

    def __call__(self, read: RunbookRead) -> tuple[str, ...]:
        self.selected_ids = ()
        self.latency_ms = 0.0
        self.request_key = None
        query = read.outcome.call.args.get("query")
        if (
            read.outcome.status != "ok"
            or read.outcome.call.tool != "search_runbook"
            or not isinstance(query, str)
            or not query.strip()
            or len(read.chunks) > _MAX_CHUNKS
        ):
            self.status = "invalid_read"
            return ()
        if not read.chunks:
            self.status = "no_chunks"
            return ()

        prompt = (
            "你负责为运营规范查询挑选直接相关的证据片段。"
            f"根据查询和下列片段选择最多 {_MAX_CITATIONS} 条，逐字复制片段 ID。"
            '只返回形如 {"citations": ["片段 ID"]} 的 JSON 对象。'
            '没有适用片段时返回 {"citations": []}。\n'
            + canon_text({
                "query": query,
                "chunks": [{"id": chunk.chunk_id, "text": chunk.text} for chunk in read.chunks],
            })
        )
        if self.counter.count(prompt) + self.reserve > self.budget:
            self.status = "over_budget"
            return ()

        request = ModelRequest(prompt, f"sha256:v1:{sha256_hex(prompt.encode('utf-8'))}", 1)
        self.request_key = request.key
        started = perf_counter()
        try:
            response = self.transport.complete(request)
        except TransportTimeout:
            self.status = "timeout"
            return ()
        except TransportFailure:
            self.status = "transport_error"
            return ()
        finally:
            self.latency_ms = round((perf_counter() - started) * 1000, 3)

        try:
            payload = json.loads(
                response, object_pairs_hook=lambda fields: dict(fields) if len(fields) == 1 else None
            )
        except json.JSONDecodeError:
            self.status = "invalid_response"
            return ()
        references = payload.get("citations") if isinstance(payload, dict) else None
        allowed = {chunk.chunk_id for chunk in read.chunks}
        if (
            not isinstance(references, list)
            or len(references) > _MAX_CITATIONS
            or any(not isinstance(reference, str) or reference not in allowed for reference in references)
            or len(set(references)) != len(references)
        ):
            self.status = "invalid_response"
            return ()
        if not references:
            self.status = "abstained"
            return ()
        self.status = "selected"
        self.selected_ids = tuple(references)
        return ("给草稿的规范引用建议 " + canon_text(references),)
