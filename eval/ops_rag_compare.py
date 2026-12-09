"""在同一份 QA 上对照 BM25、dense、混合召回及重排。"""

from __future__ import annotations

import argparse
import json
from hashlib import sha256
from pathlib import Path
from statistics import median
from time import perf_counter

from rag.chunk import load_chunks
from rag.dense import BGEEncoder
from rag.hybrid import HybridIndex

from .ops_rag import read_qa, score_ranking

_ROOT = Path(__file__).resolve().parents[1]
_VARIANTS = ("bm25", "dense", "hybrid", "hybrid_rerank")
_TARGETS = frozenset({"ops-qa-06", "ops-qa-15", "ops-qa-16", "ops-qa-18"})
_RETRIEVAL_FILES = ("rag/chunk.py", "rag/index.py", "rag/dense.py", "rag/hybrid.py",
                    "eval/ops_rag.py", "eval/ops_rag_compare.py")


def evaluate(runbooks: Path, qa: Path, model_dir: Path, *, frozen: Path | None = None) -> dict:
    qa_bytes = qa.read_bytes()
    versions, questions = read_qa(qa_bytes)
    chunks = load_chunks(runbooks, versions=versions)
    known = {chunk.chunk_id for chunk in chunks}
    for question in questions:
        missing = set(question.gold_chunk_ids) - known
        if missing:
            raise ValueError(f"{question.id}: gold 引用了不存在的 chunk {sorted(missing)}")

    started = perf_counter()
    encoder = BGEEncoder(model_dir)
    index = HybridIndex(chunks, encoder)
    build_ms = (perf_counter() - started) * 1000
    configuration = {
        "index": index.config,
        "model_files_sha256": encoder.artifact_hashes,
        "onnxruntime_version": encoder.runtime_version,
        "source_sha256": {
            name: sha256((_ROOT / name).read_bytes()).hexdigest() for name in _RETRIEVAL_FILES
        },
        "runbook_versions": versions,
        "runbook_chunks": {chunk.chunk_id: chunk.content_sha for chunk in chunks},
    }
    if frozen:
        tuning = json.loads(frozen.read_bytes())
        if configuration != tuning["configuration"]:
            raise ValueError("独立题的检索代码、模型文件和文档版本必须与冻结记录一致")
        tuning_ids = {row["id"] for row in tuning["traces"]}
        if tuning_ids.intersection(question.id for question in questions):
            raise ValueError("独立题的 ID 与调参题重叠")
        tuning_text = {row["question"].strip() for row in tuning["traces"]}
        if tuning_text.intersection(question.question.strip() for question in questions):
            raise ValueError("独立题的题面与调参题重复")

    traces = []
    for question in questions:
        elapsed_ms: dict[str, float] = {}
        variants = index.rank(question.question, elapsed_ms=elapsed_ms)
        results = {}
        for variant in _VARIANTS:
            hits = variants[variant]
            ranked = tuple(hit.chunk.chunk_id for hit in hits)
            ranks = {chunk_id: position for position, chunk_id in enumerate(ranked, 1)}
            recall, reciprocal_rank = score_ranking(ranked, question.gold_chunk_ids)
            results[variant] = {
                "ranked": [{"chunk_id": hit.chunk.chunk_id, "score": float(hit.score)} for hit in hits],
                "gold_ranks": {gold: ranks.get(gold) for gold in question.gold_chunk_ids},
                "recall_at_5": recall,
                "all_gold_at_5": recall == 1.0,
                "reciprocal_rank_at_10": reciprocal_rank,
                "latency_ms": round(elapsed_ms[variant], 3),
            }
        traces.append({
            "id": question.id,
            "question": question.question,
            "answer": question.answer,
            "annotation_note": question.annotation_note,
            "gold_chunk_ids": question.gold_chunk_ids,
            "variants": results,
        })

    summary = {}
    for variant in _VARIANTS:
        results = [row["variants"][variant] for row in traces]
        fully_recalled = sum(result["all_gold_at_5"] for result in results)
        summary[variant] = {
            "recall_at_5": sum(result["recall_at_5"] for result in results) / len(results),
            "strict_recall_at_5": fully_recalled / len(results),
            "fully_recalled": fully_recalled,
            "mrr_at_10": sum(result["reciprocal_rank_at_10"] for result in results) / len(results),
            "query_median_ms": median(result["latency_ms"] for result in results),
            "query_max_ms": max(result["latency_ms"] for result in results),
            "regressed_vs_bm25": [
                row["id"] for row in traces
                if row["variants"]["bm25"]["all_gold_at_5"]
                and not row["variants"][variant]["all_gold_at_5"]
            ],
        }
    return {
        "scope": "冻结后的独立 QA" if frozen else "原 M2 QA",
        "configuration": configuration,
        "qa_sha256": sha256(qa_bytes).hexdigest(),
        "frozen_qa_sha256": tuning["qa_sha256"] if frozen else None,
        "question_count": len(traces),
        "chunk_count": len(chunks),
        "index_build_ms": round(build_ms, 3),
        "summary": summary,
        "traces": traces,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runbooks", type=Path, default=_ROOT / "corpus" / "ops_runbook")
    parser.add_argument("--qa", type=Path, default=_ROOT / "corpus" / "ops_rag_qa.json")
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--frozen", type=Path, help="原 30 题的冻结报告")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    try:
        result = evaluate(args.runbooks, args.qa, args.model_dir, frozen=args.frozen)
        with args.out.open("x", encoding="utf-8") as stream:
            json.dump(result, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
    except (KeyError, ValueError, OSError) as exc:
        parser.error(str(exc))
    print(f"{result['scope']} | {result['question_count']} 题，{result['chunk_count']} 个 chunk")
    for name, metrics in result["summary"].items():
        print(f"{name}: Recall@5 {metrics['recall_at_5']:.4f} / {metrics['strict_recall_at_5']:.4f} "
              f"(gold 份额 / 全 gold), MRR@10 {metrics['mrr_at_10']:.4f}, "
              f"回退 {len(metrics['regressed_vs_bm25'])} 题")
    for row in result["traces"]:
        if row["id"] in _TARGETS:
            ranks = {name: list(item["gold_ranks"].values()) for name, item in row["variants"].items()}
            print(f"{row['id']}: {ranks}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
