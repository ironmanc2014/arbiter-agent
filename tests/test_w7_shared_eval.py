"""共用评测器会拒绝把有实际写入的预期拒绝案例算成通过。"""

from dataclasses import replace
import unittest

from arbiter.tokenizer import HeuristicCounter
from eval.harness import run_fixture
from eval.w7_fixtures import FIXTURES


class SharedHarnessTests(unittest.TestCase):
    def test_an_unexpected_commit_is_reported_as_a_failed_denial(self) -> None:
        fixture = FIXTURES["world"]
        changed_fixture = replace(fixture, deny=fixture.accept)

        denial = run_fixture(changed_fixture, HeuristicCounter())["denial_probe"]

        self.assertFalse(denial["passed"])
        self.assertEqual(denial["new_fact_events"], 1)
        self.assertFalse(denial["state_unchanged"])
