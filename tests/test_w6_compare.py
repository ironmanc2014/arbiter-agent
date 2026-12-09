"""W6 · 基线对比工具。

A/B 的价值全在同一个口径上，所以这个工具**不重新跑任何东西**，只读已有的两份记录。
两条边界要钉住：单题诊断文件不是跑批记录；逐题差异只报「结果变了」的题。
"""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

_MODULE_PATH = Path(__file__).resolve().parent.parent / "scripts" / "compare_baselines.py"
_spec = importlib.util.spec_from_file_location("compare_baselines", _MODULE_PATH)
assert _spec and _spec.loader
compare = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(compare)


def _record(tasks, *, calls=10, tokens_in=1000, tokens_out=500):
    return {
        "model": "fake-model",
        "summary": {
            "passed": sum(1 for task in tasks if task["status"] == "passed"),
            "completed": len(tasks),
            "model_calls": calls,
            "input_tokens": tokens_in,
            "output_tokens": tokens_out,
            "by_category": {"local": {"passed": 1, "total": 2}},
            "failure_codes": {"agent_no_proposal": 1},
        },
        "tasks": tasks,
    }


def _task(key, status, code=None):
    return {
        "key": key,
        "status": status,
        "error_code": code,
        "prompt_variant": "baseline",
    }


class LoaderTests(unittest.TestCase):
    def test_rejects_single_task_diagnostics(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "diag.json"
            path.write_text('{"task": {"key": "x"}, "responses": []}', encoding="utf-8")
            with self.assertRaises(SystemExit):
                compare._load(path)

    def test_accepts_batch_records(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "batch.json"
            path.write_text('{"tasks": []}', encoding="utf-8")
            self.assertIn("tasks", compare._load(path))


class SpecChangeTests(unittest.TestCase):
    def test_task_with_changed_spec_is_dropped_from_the_denominator(self) -> None:
        """题面变了就必须剔除：否则「改了题」会被读成「模型进步了」。"""
        left = _record([_task("a", "failed"), _task("b", "passed")])
        right = _record([_task("a", "passed"), _task("b", "passed")])
        left["tasks"][0]["spec_sha"] = "old"
        right["tasks"][0]["spec_sha"] = "new"

        self.assertEqual(compare._spec_changed(left, right), ["a"])
        effective = compare._effective_tasks(left, right, set(), ["a"])
        self.assertEqual(effective, ["b"])

    def test_legacy_records_can_be_excluded_explicitly(self) -> None:
        """老记录没有 spec_sha，只能靠 --exclude 手动排除。"""
        left = _record([_task("a", "failed"), _task("b", "passed")])
        right = _record([_task("a", "passed"), _task("b", "passed")])

        self.assertEqual(compare._spec_changed(left, right), [], "没有哈希时不该自动剔除")
        self.assertEqual(compare._effective_tasks(left, right, {"a"}, []), ["b"])

    def test_identical_specs_are_kept(self) -> None:
        left = _record([_task("a", "failed")])
        right = _record([_task("a", "passed")])
        for record in (left, right):
            record["tasks"][0]["spec_sha"] = "same"
        self.assertEqual(compare._spec_changed(left, right), [])


class DiffTests(unittest.TestCase):
    def test_only_changed_tasks_are_listed(self) -> None:
        left = _record([_task("a", "passed"), _task("b", "failed", "model_bad_json")])
        right = _record([_task("a", "passed"), _task("b", "passed")])
        self.assertEqual(compare._changed_keys(left, right), ["b"])

    def test_unchanged_failures_are_not_listed(self) -> None:
        left = _record([_task("b", "failed", "frozen_tests_touched")])
        right = _record([_task("b", "failed", "frozen_tests_touched")])
        self.assertEqual(compare._changed_keys(left, right), [])

    def test_error_code_change_counts_as_a_change(self) -> None:
        left = _record([_task("b", "failed", "model_bad_json")])
        right = _record([_task("b", "failed", "proposal_rejected")])
        self.assertEqual(compare._changed_keys(left, right), ["b"])


if __name__ == "__main__":
    unittest.main()
