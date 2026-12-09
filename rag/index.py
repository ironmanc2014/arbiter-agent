"""运营规范的中文 BM25 基线。"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Iterable

from .chunk import Chunk

_HAN = r"\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U0002fa1f\U00030000-\U000323af"
_PARTS = re.compile(rf"[a-z0-9]+|[{_HAN}]+")
_K1 = 1.2
_B = 0.75


def tokenize(text: str) -> tuple[str, ...]:
    """保留拉丁单词、数字、汉字和连续汉字的二元组。"""
    normalized = unicodedata.normalize("NFKC", text).casefold()
    terms = []
    for part in _PARTS.findall(normalized):
        if part.isascii():
            terms.append(part)
        else:
            terms.extend(part)
            terms.extend(left + right for left, right in zip(part, part[1:]))
    return tuple(terms)


@dataclass(frozen=True, slots=True)
class SearchHit:
    chunk: Chunk
    score: float


class BM25Index:
    """将分词和词频计算移到建索引阶段，查询沿倒排表计算分数。"""

    def __init__(self, chunks: Iterable[Chunk]) -> None:
        by_id: dict[str, Chunk] = {}
        lengths: dict[str, int] = {}
        postings: dict[str, list[tuple[str, int]]] = defaultdict(list)
        for chunk in chunks:
            if chunk.chunk_id in by_id:
                raise ValueError(f"索引中有重复的 chunk_id {chunk.chunk_id!r}")
            tokens = tokenize(chunk.text)
            by_id[chunk.chunk_id] = chunk
            lengths[chunk.chunk_id] = len(tokens)
            for term, frequency in Counter(tokens).items():
                postings[term].append((chunk.chunk_id, frequency))

        average = (sum(lengths.values()) / len(lengths)) if lengths else 0.0
        self._chunks = by_id
        total = len(lengths)
        self._weights: dict[str, tuple[tuple[str, float], ...]] = {}
        # 空语料和全标点语料的倒排表为空，因此只有 average 正数时才会进入循环。
        for term, entries in postings.items():
            idf = math.log1p((total - len(entries) + 0.5) / (len(entries) + 0.5))
            weights = []
            for chunk_id, frequency in entries:
                norm = _K1 * (1 - _B + _B * lengths[chunk_id] / average)
                weights.append((chunk_id, idf * frequency * (_K1 + 1) / (frequency + norm)))
            self._weights[term] = tuple(weights)

    def search(self, query: str, *, limit: int = 10) -> tuple[SearchHit, ...]:
        if limit < 0:
            raise ValueError("检索条数必须大于等于零")
        scores: dict[str, float] = defaultdict(float)
        for term in sorted(set(tokenize(query))):
            for chunk_id, score in self._weights.get(term, ()):
                scores[chunk_id] += score
        ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
        return tuple(
            SearchHit(self._chunks[chunk_id], score) for chunk_id, score in ranked[:limit]
        )

