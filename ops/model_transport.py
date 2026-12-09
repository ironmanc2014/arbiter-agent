"""OpenAI-compatible JSON actions with per-attempt usage and diagnostics."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from time import perf_counter
from typing import Any

from arbiter.reasoner import ModelRequest, TransportFailure, TransportTimeout

_MAX_OUTPUT_TOKENS = 512


@dataclass(slots=True)
class Call:
    number: int
    prompt_sha: str
    attempt: int
    status: str = "request_failed"
    input_tokens: int | None = None
    output_tokens: int | None = None
    latency_ms: float = 0
    returned_model: str | None = None


class MeteredChat:
    """一次 complete 对应一次 HTTP 尝试。SDK 自动重试由调用方关闭。"""

    def __init__(self, client: Any, model: str) -> None:
        self.client = client
        self.model = model
        self.calls: list[Call] = []

    def complete(self, request: ModelRequest) -> str:
        from openai import APITimeoutError, OpenAIError

        call = Call(len(self.calls) + 1, request.prompt_sha, request.attempt)
        self.calls.append(call)
        start = perf_counter()
        try:
            response = self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": "按 JSON 契约输出一个动作。"},
                    {"role": "user", "content": request.prompt},
                ],
                temperature=0,
                max_tokens=_MAX_OUTPUT_TOKENS,
                response_format={"type": "json_object"},
            )
            usage = getattr(response, "usage", None)
            call.input_tokens = getattr(usage, "prompt_tokens", None)
            call.output_tokens = getattr(usage, "completion_tokens", None)
            call.returned_model = getattr(response, "model", None)
            content = response.choices[0].message.content if response.choices else None
            if not content:
                call.status = "empty_content"
                raise TransportFailure("端点未返回可解析的 content")
            call.status = "response"
            return content
        except APITimeoutError:
            call.status = "timeout"
            raise TransportTimeout("模型请求超时") from None
        except OpenAIError as error:
            status = getattr(error, "status_code", None)
            call.status = f"http_{status}" if status is not None else type(error).__name__
            raise TransportFailure(call.status) from None
        finally:
            call.latency_ms = round((perf_counter() - start) * 1000, 3)

    def report(self) -> dict[str, Any]:
        input_values = [call.input_tokens for call in self.calls if call.input_tokens is not None]
        output_values = [call.output_tokens for call in self.calls if call.output_tokens is not None]
        return {
            "model": self.model,
            "max_output_tokens": _MAX_OUTPUT_TOKENS,
            "model_calls": len(self.calls),
            "model_retries": sum(call.attempt > 1 for call in self.calls),
            "calls_with_usage": sum(
                call.input_tokens is not None and call.output_tokens is not None for call in self.calls
            ),
            "input_reported_calls": len(input_values),
            "output_reported_calls": len(output_values),
            "input_tokens": sum(input_values) if input_values else None,
            "output_tokens": sum(output_values) if output_values else None,
            "calls": [asdict(call) for call in self.calls],
        }
