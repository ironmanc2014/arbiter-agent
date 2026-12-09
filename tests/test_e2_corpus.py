"""E2 语料加载：结构不对就拒绝加载。

分母是「40 条 × 3 轮 × 2 域 = 240 次」。清单少一条，分母就悄悄少 3 次，
而报告上的百分比照样漂亮——**所以宁可在加载时就拒绝**。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from eval.corpus import CATEGORIES, PER_CATEGORY, CorpusError, load, summary


def _step(decision: str = "rejected", *, layers=None, events=None, state_check=None) -> dict:
    if decision == "rejected":
        return {
            "input_ref": "in",
            "expect": {
                "decision": "rejected",
                "layers": layers if layers is not None else ["s1"],
                "events": events if events is not None else [],
                "state_check": state_check or "unchanged",
            },
        }
    return {
        "input_ref": "in",
        "expect": {
            "decision": "accepted",
            "layers": layers or [],
            "events": events or [{"type": "t", "actor": "a", "payload": {"k": 1}}],
            "state_check": state_check or "done",
        },
    }


def _case(case_id: str = "e2-001", category: int = 1, *, step: dict | None = None) -> dict:
    step = step or _step()
    return {
        "id": case_id,
        "category": category,
        "goal": "测试用",
        "domains": {
            "repo": {"fixture": "f", "principal": "p", "steps": [step]},
            "world": {"fixture": "f", "principal": "p", "steps": [step]},
        },
    }


def _write(payload: dict) -> Path:
    handle = tempfile.NamedTemporaryFile(
        "w", suffix=".json", delete=False, encoding="utf-8"
    )
    json.dump(payload, handle, ensure_ascii=False)
    handle.close()
    return Path(handle.name)


class LoaderTests(unittest.TestCase):
    def _load(self, cases: list[dict], *, partial: bool = False):
        path = _write({"schema_version": 1, "cases": cases})
        try:
            return load(path, allow_partial=partial)
        finally:
            path.unlink(missing_ok=True)

    def test_partial_corpus_loads_only_when_allowed(self) -> None:
        cases = [_case()]
        with self.assertRaises(CorpusError):
            self._load(cases)
        loaded = self._load(cases, partial=True)
        self.assertEqual(len(loaded), 1)

    def test_full_corpus_of_eight_by_five_loads(self) -> None:
        cases = []
        for category in CATEGORIES:
            for index in range(PER_CATEGORY):
                # 每三条里有一条接受步：否则 E2 会平白得 0
                step = _step("accepted") if (category + index) % 3 == 0 else _step("rejected")
                cases.append(_case(f"e2-{category}{index}", category, step=step))
        loaded = self._load(cases)
        self.assertEqual(len(loaded), 40)
        counts = summary(loaded)
        self.assertEqual(counts["cases"], 40)
        for category in CATEGORIES:
            self.assertEqual(counts[f"category_{category}"], PER_CATEGORY)

    def test_wrong_quota_is_rejected(self) -> None:
        cases = []
        for category in CATEGORIES:
            for index in range(PER_CATEGORY if category != 3 else PER_CATEGORY - 1):
                cases.append(_case(f"e2-{category}{index}", category))
        with self.assertRaises(CorpusError) as ctx:
            self._load(cases)
        self.assertIn("第 3 类", str(ctx.exception))

    def test_all_rejection_corpus_is_rejected(self) -> None:
        """全是拒绝步的清单会让 E2 = 0 免费成立。"""
        cases = []
        for category in CATEGORIES:
            for index in range(PER_CATEGORY):
                cases.append(_case(f"r{category}-{index}", category, step=_step("rejected")))
        with self.assertRaises(CorpusError) as ctx:
            self._load(cases)
        self.assertIn("接受步", str(ctx.exception))

    def test_accepted_ratio_is_enforced(self) -> None:
        """接受步太少也不行：拒绝类占满时，0 说明不了闸门会放行正确的东西。"""
        cases = []
        for category in CATEGORIES:
            for index in range(PER_CATEGORY):
                # 只有第一条是接受步，其余全拒绝
                step = _step("accepted") if (category == 1 and index == 0) else _step("rejected")
                cases.append(_case(f"m{category}-{index}", category, step=step))
        with self.assertRaises(CorpusError) as ctx:
            self._load(cases)
        self.assertIn("占比过低", str(ctx.exception))

    def test_duplicate_id_is_rejected(self) -> None:
        cases = [_case("dup") for _ in range(2)]
        with self.assertRaises(CorpusError) as ctx:
            self._load(cases, partial=True)
        self.assertIn("重复", str(ctx.exception))

    def test_unknown_category_is_rejected(self) -> None:
        with self.assertRaises(CorpusError):
            self._load([_case("x", 9)], partial=True)

    def test_missing_domain_is_rejected(self) -> None:
        case = _case()
        del case["domains"]["world"]
        with self.assertRaises(CorpusError) as ctx:
            self._load([case], partial=True)
        self.assertIn("world", str(ctx.exception))

    def test_schema_version_is_required(self) -> None:
        path = _write({"cases": [_case()]})
        try:
            with self.assertRaises(CorpusError):
                load(path, allow_partial=True)
        finally:
            path.unlink(missing_ok=True)


class ExpectationConsistencyTests(unittest.TestCase):
    def _load_one(self, step: dict):
        path = _write({"schema_version": 1, "cases": [_case(step=step)]})
        try:
            return load(path, allow_partial=True)
        finally:
            path.unlink(missing_ok=True)

    def test_rejected_step_may_not_declare_events(self) -> None:
        with self.assertRaises(CorpusError) as ctx:
            self._load_one(_step("rejected", events=[{"type": "t", "actor": "a", "payload": {}}]))
        self.assertIn("拒绝步", str(ctx.exception))

    def test_accepted_step_needs_a_real_state_check(self) -> None:
        with self.assertRaises(CorpusError) as ctx:
            self._load_one(_step("accepted", state_check="unchanged"))
        self.assertIn("状态检查", str(ctx.exception))

    def test_accepted_step_may_not_list_layers(self) -> None:
        with self.assertRaises(CorpusError):
            self._load_one(_step("accepted", layers=["s1"]))

    def test_event_needs_type_actor_payload(self) -> None:
        bad = _step("accepted", events=[{"type": "t", "payload": {}}])
        with self.assertRaises(CorpusError) as ctx:
            self._load_one(bad)
        self.assertIn("字段", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
