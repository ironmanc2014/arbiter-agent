"""Evaluate the review workflow on held-out runbook questions with LangSmith."""

import argparse
import json
import tempfile
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from langsmith import Client, evaluate
from langsmith.schemas import Example

from arbiter import Principal, SqliteStore
from ops.application import OpsApplication
from ops.pack import OpsPack
from ops.retrieval import RunbookRetriever
from rag.chunk import load_chunks
from rag.index import BM25Index
from workflows.graph import WorkflowService

ROOT = Path(__file__).resolve().parents[1]
DATASET = "arbiter-ops-runbook-holdout-v1"


def source_recall(outputs: dict, reference_outputs: dict) -> float:
    expected = set(reference_outputs["gold_chunk_ids"])
    return len(expected.intersection(outputs["source_ids"])) / len(expected)


def evaluate_review(*, upload: bool = False, limit: int | None = None):
    corpus = json.loads((ROOT / "corpus/ops_rag_holdout.json").read_text(encoding="utf-8"))
    questions = corpus["questions"][:limit]
    chunks = load_chunks(ROOT / "corpus/ops_runbook", versions=corpus["versions"])
    retriever = RunbookRetriever(BM25Index(chunks))
    client = Client(auto_batch_tracing=upload)
    try:
        dataset_id = uuid5(NAMESPACE_URL, DATASET)
        if upload:
            dataset = (client.read_dataset(dataset_name=DATASET) if client.has_dataset(dataset_name=DATASET)
                       else client.create_dataset(dataset_name=DATASET))
            dataset_id = dataset.id
        examples = [
            Example(id=uuid5(dataset_id, item["id"]), dataset_id=dataset_id,
                    inputs={"question": item["question"]},
                    outputs={"gold_chunk_ids": item["gold_chunk_ids"]})
            for item in questions
        ]
        if upload:
            existing = {item.id for item in client.list_examples(dataset_id=dataset_id)}
            for item in examples:
                if item.id not in existing:
                    client.create_example(dataset_id=dataset_id, example_id=item.id,
                                          inputs=item.inputs, outputs=item.outputs)

        def target(inputs: dict) -> dict:
            with tempfile.TemporaryDirectory() as folder, SqliteStore(Path(folder) / "ledger.db") as store:
                app = OpsApplication(store, OpsPack({"reader": "ops"}, {}))
                graph = WorkflowService(Path(folder) / "flow.db", app, retriever, tracing=upload)
                try:
                    result = graph.start(Principal("reader"), "eval", "review", inputs["question"])
                    return {"source_ids": [s["chunk_id"] for s in result["result"]["sources"]]}
                finally:
                    graph.close()

        rows = evaluate(target, data=examples, evaluators=[source_recall], client=client,
                        upload_runs=upload, experiment_prefix="arbiter-review", max_concurrency=0)
        scores = []
        for row in rows:
            feedback = row["evaluation_results"]["results"]
            if row["run"].error or not feedback or feedback[0].score is None:
                raise RuntimeError("LangSmith evaluation failed to score a run")
            scores.append(feedback[0].score)
        return {"cases": len(scores), "source_recall_at_5": sum(scores) / len(scores)}
    finally:
        client.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upload", action="store_true", help="Upload dataset, runs and scores to LangSmith")
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    if args.limit is not None and args.limit <= 0:
        parser.error("--limit must be positive")
    print(json.dumps(evaluate_review(upload=args.upload, limit=args.limit)))


if __name__ == "__main__":
    main()
