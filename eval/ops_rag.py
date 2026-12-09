"""运行运营规范的 BM25 检索评测。"""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from rag.chunk import load_chunks
from rag.index import BM25Index

_ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True, slots=True)
class Question:
    id: str
    question: str
    answer: str
    gold_chunk_ids: tuple[str, ...]
    annotation_note: str


def _text(raw: dict, key: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"QA 字段 {key!r} 必须是非空字符串")
    return value


def read_qa(source: bytes) -> tuple[dict[str, str], tuple[Question, ...]]:
    data = json.loads(source)
    if not isinstance(data, dict) or type(data.get("schema_version")) is not int or data["schema_version"] != 1:
        raise ValueError("QA 的 schema_version 必须为 1")
    versions = data.get("versions")
    if not isinstance(versions, dict) or not versions or any(
        not doc_id or not isinstance(version, str) or not version for doc_id, version in versions.items()
    ):
        raise ValueError("QA 必须声明参与评测的文档版本")
    raw_questions = data.get("questions")
    if not isinstance(raw_questions, list) or not raw_questions:
        raise ValueError("QA 必须有题目")
    questions: list[Question] = []
    seen: set[str] = set()
    for raw in raw_questions:
        if not isinstance(raw, dict):
            raise ValueError("QA 题目必须是对象")
        question_id = _text(raw, "id")
        if question_id in seen:
            raise ValueError(f"重复题号 {question_id!r}")
        seen.add(question_id)
        gold = raw.get("gold_chunk_ids")
        if (
            not isinstance(gold, list) or not gold
            or any(not isinstance(item, str) or not item for item in gold)
            or len(gold) != len(set(gold))
        ):
            raise ValueError(f"{question_id}: gold_chunk_ids 必须是非空且去重的 ID 列表")
        questions.append(
            Question(question_id, _text(raw, "question"), _text(raw, "answer"),
                     tuple(gold), _text(raw, "annotation_note"))
        )
    return versions, tuple(questions)


def score_ranking(ranked: tuple[str, ...], gold: tuple[str, ...]) -> tuple[float, float]:
    gold_ids = set(gold)
    recall = len(set(ranked[:5]) & gold_ids) / len(gold_ids)
    first_gold = next((rank for rank, item in enumerate(ranked[:10], 1) if item in gold_ids), None)
    return recall, 1 / first_gold if first_gold is not None else 0.0


def evaluate(runbooks: Path, qa: Path) -> dict:
    qa_bytes = qa.read_bytes()
    versions, questions = read_qa(qa_bytes)
    chunks = load_chunks(runbooks, versions=versions)
    known = {chunk.chunk_id for chunk in chunks}
    for question in questions:
        missing = set(question.gold_chunk_ids) - known
        if missing:
            raise ValueError(f"{question.id}: gold 引用了不存在的 chunk {sorted(missing)}")
    index = BM25Index(chunks)

    traces = []
    for question in questions:
        hits = index.search(question.question, limit=10)
        ranked = tuple(hit.chunk.chunk_id for hit in hits)
        recall, reciprocal_rank = score_ranking(ranked, question.gold_chunk_ids)
        traces.append({
            "id": question.id,
            "question": question.question,
            "answer": question.answer,
            "annotation_note": question.annotation_note,
            "gold_chunk_ids": question.gold_chunk_ids,
            "ranked": [{"chunk_id": hit.chunk.chunk_id, "score": hit.score} for hit in hits],
            "recall_at_5": recall,
            "all_gold_at_5": recall == 1.0,
            "reciprocal_rank_at_10": reciprocal_rank,
            "missing_gold_at_5": sorted(set(question.gold_chunk_ids) - set(ranked[:5])),
        })

    return {
        "algorithm": "BM25",
        "scope": "本地示例规范的小语料检索基线",
        "document_count": len(versions),
        "chunk_count": len(chunks),
        "qa_sha256": sha256(qa_bytes).hexdigest(),
        "document_versions": versions,
        "chunks": [
            {"chunk_id": chunk.chunk_id, "content_sha": chunk.content_sha,
             "start_line": chunk.start_line, "end_line": chunk.end_line}
            for chunk in chunks
        ],
        "question_count": len(traces),
        "recall_at_5": sum(row["recall_at_5"] for row in traces) / len(traces),
        "strict_recall_at_5": sum(row["all_gold_at_5"] for row in traces) / len(traces),
        "mrr_at_10": sum(row["reciprocal_rank_at_10"] for row in traces) / len(traces),
        "traces": traces,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runbooks", type=Path, default=_ROOT / "corpus" / "ops_runbook")
    parser.add_argument("--qa", type=Path, default=_ROOT / "corpus" / "ops_rag_qa.json")
    parser.add_argument("--out", type=Path, help="output JSON with per-question rankings")
    args = parser.parse_args()
    try:
        result = evaluate(args.runbooks, args.qa)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    if args.out:
        args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"BM25 | questions={result['question_count']} | documents={result['document_count']} | chunks={result['chunk_count']}")
    print(f"Recall@5 (gold share)={result['recall_at_5']:.4f}")
    print(f"Recall@5 (all gold)={result['strict_recall_at_5']:.4f}")
    print(f"MRR@10={result['mrr_at_10']:.4f}")
    if args.out:
        print(f"Trace: {args.out}")
    else:
        print(json.dumps(result["traces"], ensure_ascii=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

