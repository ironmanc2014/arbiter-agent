"""W4 · Reasoner：把不可信的模型输出收紧成可受理的提案。

两条路径是这一层的验收标准：

    A. 坏 JSON → 重试 → 成功（重试是**有限**的，且每次错误都被记下来）
    B. 连续超时 → 预算耗尽 → 降级（不是无限重试，也不是抛异常）

还有一条不显眼但最要紧的：**模型引用的证据必须来自这次装配**。
没有这条，模型可以引用一条它「记得」但根本没看到的事实——幻觉只是换了个入口。
"""

from __future__ import annotations

import unittest

from arbiter.composer import Composer, PromptTemplate
from arbiter.evidence import EvidenceView
from arbiter.models import Principal
from arbiter.reasoner import Reasoner, TransportFailure, TransportTimeout, degrade_level
from bench.ledger_session import build_live
from bench.scripted_model import (
    BAD_JSON,
    CONNECTION_LOST,
    TIMEOUT,
    ScriptedTransport,
    ok_response,
)
from packs import ledger

TEMPLATE = PromptTemplate(
    system="你是操作代理，只能提交提案。",
    tools="可用：check_balance。提案类型：deposit / withdraw / annotate。",
    contract='输出 JSON：{"type","payload","evidence":[...]}。',
)


class ReasonerTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.live = build_live(10)
        view = EvidenceView.build(
            self.live.store, ledger, Principal("ada"), self.live.store.head_seq()
        )
        self.assembly = Composer(ledger, TEMPLATE, budget=2048, reserve=400).assemble(
            ledger.resolve_task("top_up", account="ada", target=200), view, self.live.kernel.state()
        )
        assert self.assembly.sendable

    def tearDown(self) -> None:
        self.live.close()

    def _reasoner(self, script, *, attempts: int = 3) -> tuple[Reasoner, ScriptedTransport]:
        transport = ScriptedTransport(script)
        return Reasoner(transport, max_attempts=attempts), transport


class RetryTests(ReasonerTestCase):
    def test_bad_json_then_success(self) -> None:
        """路径 A：第一次坏 JSON，第二次给了合法响应。"""
        good = ok_response(
            "deposit", {"account": "ada", "amount": 10}, [next(iter(self.assembly.required_ids))]
        )
        reasoner, transport = self._reasoner([BAD_JSON, good])

        outcome = reasoner.reason(self.assembly)

        self.assertTrue(outcome.ok, str(outcome))
        self.assertEqual(outcome.attempts, 2)
        self.assertEqual(transport.calls, 2)
        self.assertTrue(any("bad_json" in error for error in outcome.errors))
        self.assertFalse(outcome.degraded)
        self.assertEqual(outcome.proposal.type, "deposit")

    def test_valid_on_first_try(self) -> None:
        good = ok_response("deposit", {"account": "ada", "amount": 10})
        reasoner, transport = self._reasoner([good])
        outcome = reasoner.reason(self.assembly)
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.attempts, 1)
        self.assertEqual(transport.remaining, 0)

    def test_schema_error_is_retried(self) -> None:
        good = ok_response("deposit", {"account": "ada", "amount": 10})
        reasoner, _ = self._reasoner(['["not", "an", "object"]', good])
        outcome = reasoner.reason(self.assembly)
        self.assertTrue(outcome.ok, str(outcome))
        self.assertEqual(outcome.attempts, 2)
        self.assertTrue(any("bad_schema" in error for error in outcome.errors))

    def test_retry_is_bounded(self) -> None:
        """重试是有限责任：三次都坏，就必须停。"""
        reasoner, transport = self._reasoner([BAD_JSON] * 5, attempts=3)
        outcome = reasoner.reason(self.assembly)
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.attempts, 3)
        self.assertEqual(transport.calls, 3, "不该超过 max_attempts 次调用")
        self.assertEqual(transport.remaining, 2)


class DegradationTests(ReasonerTestCase):
    def test_consecutive_timeouts_exhaust_budget(self) -> None:
        """路径 B：连续超时 → 降级。"""
        reasoner, transport = self._reasoner([TIMEOUT] * 3)

        outcome = reasoner.reason(self.assembly)

        self.assertFalse(outcome.ok)
        self.assertTrue(outcome.degraded)
        self.assertEqual(outcome.attempts, 3)
        self.assertEqual(transport.calls, 3)
        self.assertTrue(all("transport_timeout" in error for error in outcome.errors))
        self.assertEqual(degrade_level(outcome), "L3", "连不上就该走预置行为，别再等")

    def test_transport_failure_also_degrades(self) -> None:
        reasoner, _ = self._reasoner([CONNECTION_LOST, CONNECTION_LOST, CONNECTION_LOST])
        outcome = reasoner.reason(self.assembly)
        self.assertTrue(outcome.degraded)

    def test_bad_json_exhausts_to_l2(self) -> None:
        reasoner, _ = self._reasoner([BAD_JSON] * 3)
        outcome = reasoner.reason(self.assembly)
        self.assertTrue(outcome.degraded)
        self.assertEqual(degrade_level(outcome), "L2", "模型在说话只是说错了，可以用模板兜")

    def test_unsendable_assembly_short_circuits(self) -> None:
        """装配本来就没通过（证据不足 / 超预算），不该去打扰模型。"""
        broken = Composer(ledger, TEMPLATE, budget=10, reserve=5).assemble(
            ledger.resolve_task("top_up", account="ada", target=200),
            EvidenceView.build(
                self.live.store, ledger, Principal("ada"), self.live.store.head_seq()
            ),
            self.live.kernel.state(),
        )
        self.assertFalse(broken.sendable)

        reasoner, transport = self._reasoner([BAD_JSON])
        outcome = reasoner.reason(broken)

        self.assertFalse(outcome.ok)
        self.assertTrue(outcome.degraded)
        self.assertEqual(outcome.attempts, 0)
        self.assertEqual(transport.calls, 0, "不可发送的装配不该发起调用")


class EvidenceProvenanceTests(ReasonerTestCase):
    def test_evidence_outside_assembly_is_rejected(self) -> None:
        """模型引用了一条本次装配里没有的事件——幻觉，或者更糟：编造的证据。"""
        fabricated = ok_response(
            "deposit", {"account": "ada", "amount": 10}, ["evt_999999"]
        )
        reasoner, _ = self._reasoner([fabricated, fabricated], attempts=2)

        outcome = reasoner.reason(self.assembly)

        self.assertFalse(outcome.ok)
        self.assertTrue(
            any("evidence_not_in_context" in error for error in outcome.errors),
            outcome.errors,
        )

    def test_evidence_inside_assembly_is_accepted(self) -> None:
        allowed = sorted(self.assembly.evidence_ids)[:2]
        good = ok_response("deposit", {"account": "ada", "amount": 10}, allowed)
        reasoner, _ = self._reasoner([good])

        outcome = reasoner.reason(self.assembly)

        self.assertTrue(outcome.ok, str(outcome))
        self.assertTrue(set(outcome.proposal.evidence) <= self.assembly.evidence_ids)

    def test_proposal_id_is_derived_when_missing(self) -> None:
        good = ok_response("deposit", {"account": "ada", "amount": 10})
        reasoner, _ = self._reasoner([good])
        outcome = reasoner.reason(self.assembly)
        self.assertTrue(outcome.ok)
        self.assertTrue(outcome.proposal.proposal_id.startswith("prop_"))

    def test_proposal_is_bound_to_assembly_position(self) -> None:
        good = ok_response("deposit", {"account": "ada", "amount": 10})
        reasoner, _ = self._reasoner([good])
        outcome = reasoner.reason(self.assembly)
        self.assertEqual(outcome.proposal.based_on_version, self.assembly.head_seq)


if __name__ == "__main__":
    unittest.main()
