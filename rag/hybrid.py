"""用 BM25 和向量召回生成候选，再按段内相关性重排。"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Sequence
from time import perf_counter
from typing import Protocol

import numpy as np

from .chunk import Chunk
from .index import BM25Index, SearchHit

_SENTENCE_END = re.compile(r"[。！？；!?;\n]+")
_CANDIDATES_PER_RETRIEVER = 20
_RRF_OFFSET = 10
_DOCUMENT_WEIGHT = 0.25
_PASSAGE_WEIGHT = 0.25
_BM25_WEIGHT = 0.50


class Encoder(Protocol):
    def encode(self, texts: Sequence[str], *, query: bool = False) -> np.ndarray: ...


def _passages(chunk: Chunk) -> tuple[str, ...]:
    body = chunk.text.partition("\n")[2].strip()
    sentences = tuple(sentence.strip() for sentence in _SENTENCE_END.split(body) if sentence.strip())
    return tuple(f"{chunk.heading}\n{sentence}" for sentence in sentences) or (chunk.text,)


def _normalized(values: np.ndarray) -> np.ndarray:
    extent = values.max() - values.min()
    if extent == 0:
        return np.zeros_like(values)
    return (values - values.min()) / extent


class HybridIndex:
    """倒数排名融合召回。重排只调整同一候选集的顺序。"""

    def __init__(self, chunks: Iterable[Chunk], encoder: Encoder) -> None:
        self._chunks = tuple(chunks)
        self._bm25 = BM25Index(self._chunks)
        self._by_id = {chunk.chunk_id: chunk for chunk in self._chunks}
        self._encoder = encoder
        self.config = {
            "candidate_limit_per_retriever": _CANDIDATES_PER_RETRIEVER,
            "fusion": "equal_weight_reciprocal_rank",
            "rrf_offset": _RRF_OFFSET,
            "dense_similarity": "cosine",
            "rerank_passage": "heading_and_sentence_max_cosine",
            "rerank_normalization": "candidate_min_max",
            "rerank_document_weight": _DOCUMENT_WEIGHT,
            "rerank_passage_weight": _PASSAGE_WEIGHT,
            "rerank_bm25_weight": _BM25_WEIGHT,
        }
        passages = []
        self._passage_ranges: dict[str, slice] = {}
        for chunk in self._chunks:
            start = len(passages)
            passages.extend(_passages(chunk))
            self._passage_ranges[chunk.chunk_id] = slice(start, len(passages))
        if self._chunks:
            self._document_vectors = encoder.encode([chunk.text for chunk in self._chunks])
            self._passage_vectors = encoder.encode(passages)

    def rank(
        self, query: str, *, elapsed_ms: dict[str, float] | None = None,
    ) -> dict[str, tuple[SearchHit, ...]]:
        if not self._chunks:
            stages = ("bm25", "dense", "hybrid", "hybrid_rerank")
            if elapsed_ms is not None:
                elapsed_ms.update(dict.fromkeys(stages, 0.0))
            return dict.fromkeys(stages, ())
        started = perf_counter()
        bm25 = self._bm25.search(query, limit=len(self._chunks))
        dense_start = perf_counter()
        query_vector = self._encoder.encode([query], query=True)[0]
        dense_scores = self._document_vectors @ query_vector
        dense = self._sort_hits({
            chunk.chunk_id: float(score) for chunk, score in zip(self._chunks, dense_scores, strict=True)
        })
        fusion_start = perf_counter()
        hybrid = self._fuse(bm25, dense)
        rerank_start = perf_counter()
        reranked = self._rerank(query_vector, hybrid, bm25, dense)
        if elapsed_ms is not None:
            elapsed_ms.update({
                "bm25": (dense_start - started) * 1000,
                "dense": (fusion_start - dense_start) * 1000,
                "hybrid": (rerank_start - started) * 1000,
                "hybrid_rerank": (perf_counter() - started) * 1000,
            })
        return {"bm25": bm25, "dense": dense, "hybrid": hybrid, "hybrid_rerank": reranked}

    def _sort_hits(self, scores: dict[str, float]) -> tuple[SearchHit, ...]:
        ordered = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
        return tuple(SearchHit(self._by_id[chunk_id], score) for chunk_id, score in ordered)

    def _fuse(
        self, bm25: tuple[SearchHit, ...], dense: tuple[SearchHit, ...],
    ) -> tuple[SearchHit, ...]:
        scores: dict[str, float] = defaultdict(float)
        for ranked in (bm25, dense):
            for rank, hit in enumerate(ranked[:_CANDIDATES_PER_RETRIEVER], 1):
                scores[hit.chunk.chunk_id] += 1 / (_RRF_OFFSET + rank)
        return self._sort_hits(scores)

    def _rerank(
        self,
        query_vector: np.ndarray,
        candidates: tuple[SearchHit, ...],
        bm25: tuple[SearchHit, ...],
        dense: tuple[SearchHit, ...],
    ) -> tuple[SearchHit, ...]:
        ids = [hit.chunk.chunk_id for hit in candidates]
        bm25_scores = {hit.chunk.chunk_id: hit.score for hit in bm25}
        document_scores = {hit.chunk.chunk_id: hit.score for hit in dense}
        passages = np.array([
            (self._passage_vectors[self._passage_ranges[chunk_id]] @ query_vector).max()
            for chunk_id in ids
        ])
        documents = np.array([document_scores[chunk_id] for chunk_id in ids])
        lexical = np.array([bm25_scores.get(chunk_id, 0.0) for chunk_id in ids])
        scores = (
            _DOCUMENT_WEIGHT * _normalized(documents)
            + _PASSAGE_WEIGHT * _normalized(passages)
            + _BM25_WEIGHT * _normalized(lexical)
        )
        return self._sort_hits(dict(zip(ids, map(float, scores), strict=True)))
