"""真实 API 适配器的**假端点**测试。

没有凭据也能验的东西：请求形状、用量记录、缺失用量的处理、超时分类。
验不了的东西：真实端点是否接受 `response_format`、模型是否真按契约输出。
所以这些用例通过 ≠ 适配器可用，只是「接线正确」。
"""

from __future__ import annotations

from contextlib import redirect_stdout
import importlib
import io
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from arbiter.reasoner import ModelRequest, TransportTimeout


class _FakeCompletions:
    def __init__(self, content: str, usage: object | None) -> None:
        self.content = content
        self.usage = usage
        self.requests: list[dict] = []

    def create(self, **kwargs):
        self.requests.append(kwargs)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=self.content))],
            usage=self.usage,
        )


class _TimeoutCompletions:
    def create(self, **kwargs):
        class APITimeoutError(Exception):
            pass

        raise APITimeoutError("upstream timeout")


def _install_fake(completions) -> tuple[object, object]:
    openai = importlib.import_module("openai")
    original = openai.OpenAI
    fake = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    openai.OpenAI = lambda **_kwargs: fake  # type: ignore[assignment]
    return openai, original


def _request(prompt: str = "请输出 JSON") -> ModelRequest:
    return ModelRequest(prompt=prompt, prompt_sha="sha256:v1:abc", attempt=1)


class RequestShapeTests(unittest.TestCase):
    def test_request_carries_prompt_and_json_mode(self) -> None:
        from bench.api_transport import OpenAIChatTransport

        completions = _FakeCompletions('{"ok": true}', usage=None)
        openai, original = _install_fake(completions)
        try:
            transport = OpenAIChatTransport(model="m", api_key="k")
            text = transport.complete(_request())
        finally:
            openai.OpenAI = original  # type: ignore[assignment]

        self.assertEqual(text, '{"ok": true}')
        call = completions.requests[0]
        self.assertEqual(call["model"], "m")
        self.assertEqual(call["messages"][1]["content"], "请输出 JSON")
        self.assertEqual(call["response_format"], {"type": "json_object"})
        self.assertEqual(call["temperature"], 0)


class UsageTests(unittest.TestCase):
    def test_usage_is_recorded_per_call(self) -> None:
        from bench.api_transport import OpenAIChatTransport

        usage = SimpleNamespace(prompt_tokens=120, completion_tokens=30)
        completions = _FakeCompletions("{}", usage=usage)
        openai, original = _install_fake(completions)
        try:
            transport = OpenAIChatTransport(model="m", api_key="k")
            transport.complete(_request())
            transport.complete(_request())
            summary = transport.usage_summary()
        finally:
            openai.OpenAI = original  # type: ignore[assignment]

        self.assertIsNotNone(summary)
        assert summary is not None
        self.assertEqual(summary["calls"], 2)
        self.assertEqual(summary["calls_with_usage"], 2)
        self.assertEqual(summary["input_tokens"], 240)
        self.assertEqual(summary["output_tokens"], 60)

    def test_missing_usage_is_null_not_zero(self) -> None:
        """端点没返回 usage 时记 None：写 0 会被读成「确实用了零个 token」。"""
        from bench.api_transport import OpenAIChatTransport

        completions = _FakeCompletions("{}", usage=None)
        openai, original = _install_fake(completions)
        try:
            transport = OpenAIChatTransport(model="m", api_key="k")
            transport.complete(_request())
            call = transport.calls[0]
            summary = transport.usage_summary()
        finally:
            openai.OpenAI = original  # type: ignore[assignment]

        self.assertIsNone(call.input_tokens)
        self.assertIsNone(call.output_tokens)
        self.assertFalse(call.has_usage)
        assert summary is not None
        self.assertEqual(summary["calls"], 1)
        self.assertEqual(summary["calls_with_usage"], 0, "有几次调用真的带回了用量，必须单独报")


class TransportErrorTests(unittest.TestCase):
    def test_timeout_is_classified(self) -> None:
        from bench.api_transport import OpenAIChatTransport

        openai, original = _install_fake(_TimeoutCompletions())
        try:
            transport = OpenAIChatTransport(model="m", api_key="k")
            with self.assertRaises(TransportTimeout):
                transport.complete(_request())
        finally:
            openai.OpenAI = original  # type: ignore[assignment]

    def test_missing_key_fails_loudly(self) -> None:
        from bench.api_transport import OpenAIChatTransport

        with self.assertRaises(ValueError):
            OpenAIChatTransport(model="m", api_key="")


class PreflightTests(unittest.TestCase):
    api_key = "test-preflight-secret"

    def setUp(self) -> None:
        for name, value in {"ARBITER_MODEL": "m", "ARBITER_API_KEY": self.api_key}.items():
            previous = os.environ.get(name)
            if previous is None:
                self.addCleanup(os.environ.pop, name, None)
            else:
                self.addCleanup(os.environ.__setitem__, name, previous)
            os.environ[name] = value

    def test_default_preflight_checks_full_json_with_one_call(self) -> None:
        from scripts import preflight_api

        for response, status in (('{"ok":true}', 0), ('{"ok":true}{"ok":true}', 1)):
            with self.subTest(response=response):
                completions = _FakeCompletions(response, usage=None)
                with patch(
                    "openai.OpenAI", return_value=SimpleNamespace(
                        chat=SimpleNamespace(completions=completions)
                    )
                ), redirect_stdout(io.StringIO()):
                    self.assertEqual(preflight_api.main([]), status)
                self.assertEqual(len(completions.requests), 1)

    def test_task_diagnostic_keeps_full_responses_and_rounds(self) -> None:
        from scripts import preflight_api

        secret = self.api_key
        response = '{"action":"tool","tool":"list_files"}' + "x" * 450 + secret
        completions = _FakeCompletions(response, usage=None)
        stdout = io.StringIO()
        with patch(
            "openai.OpenAI", return_value=SimpleNamespace(
                chat=SimpleNamespace(completions=completions)
            )
        ), redirect_stdout(stdout):
            self.assertEqual(preflight_api.main(["--task", "units_vs_legacy"]), 1)
        output = stdout.getvalue()
        self.assertNotIn(secret, output)
        report = json.loads("{" + output.partition("\n{")[2])
        self.assertEqual(report["task"]["error_code"], "model_bad_json")
        self.assertEqual(report["task"]["rounds"][0]["attempts"], 2)
        self.assertEqual(report["task"]["model_calls"], 2)
        self.assertEqual(len(completions.requests), 2)
        self.assertEqual(
            [call["response"] for call in report["responses"]],
            [response.replace(secret, "[redacted]")] * 2,
        )


if __name__ == "__main__":
    unittest.main()
