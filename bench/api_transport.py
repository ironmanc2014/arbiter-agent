"""真实 API 传输层 —— **尚未验证**（本机没有可用凭据）。

它只实现 `ModelTransport.complete`，所以 Reasoner、工具循环、装配器一行都不用改。
未验证的意思是：代码写完了，但**没有对真实端点跑过**。第一次跑之前，把它当草稿。

用法：

    set ARBITER_API_KEY=sk-...
    set ARBITER_MODEL=gpt-4o-mini
    set ARBITER_TRANSPORT=api
    python scripts/w6_tasks.py

环境变量：
    ARBITER_API_KEY      必填
    ARBITER_MODEL        必填（模型 id）
    ARBITER_BASE_URL     可选（兼容 OpenAI 协议的端点）
    ARBITER_TIMEOUT_S    可选，默认 60

用量按**每次调用**记在 `calls` 里，`usage_summary()` 给汇总。
接上之后 `TaskRecord.model_calls` 与 `model_usage` 才有真实数字。
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Any

from arbiter.reasoner import ModelRequest, TransportFailure, TransportTimeout


@dataclass(slots=True)
class CallUsage:
    attempt: int
    # 端点没返回 usage 时记 None，**不要写 0**——
    # 0 会被当成「确实用了零个 token」，那是另一个意思。
    input_tokens: int | None
    output_tokens: int | None
    latency_ms: int

    @property
    def has_usage(self) -> bool:
        return self.input_tokens is not None or self.output_tokens is not None


@dataclass(slots=True)
class OpenAIChatTransport:
    model: str
    api_key: str
    base_url: str | None = None
    timeout_s: float = 60.0
    # DeepSeek 默认思考模式下**会忽略 temperature**；保留这个参数只为兼容其它端点。
    # 也就是说：别指望靠 temperature=0 拿到确定性，那是装配与闸门的职责，不是采样参数的。
    temperature: float = 0.0
    calls: list[CallUsage] = field(default_factory=list)
    # slots=True 下必须在字段里声明，否则 __post_init__ 里赋不进去
    _client: Any = field(init=False, repr=False, default=None)

    def __post_init__(self) -> None:
        if not self.api_key:
            raise ValueError("缺少 api_key：设置环境变量 ARBITER_API_KEY")
        from openai import OpenAI

        self._client = OpenAI(api_key=self.api_key, base_url=self.base_url, timeout=self.timeout_s)

    # ------------------------------------------------------------------ 传输
    def complete(self, request: ModelRequest) -> str:
        started = time.perf_counter()
        try:
            response = self._client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": "按用户给出的 JSON 契约输出，不要额外解释。"},
                    {"role": "user", "content": request.prompt},
                ],
                temperature=self.temperature,
                response_format={"type": "json_object"},
            )
        except Exception as exc:  # noqa: BLE001 - 区分超时与其它故障
            if "timeout" in type(exc).__name__.lower():
                raise TransportTimeout(str(exc)) from exc
            raise TransportFailure(f"{type(exc).__name__}: {exc}") from exc

        latency_ms = int((time.perf_counter() - started) * 1000)
        usage = getattr(response, "usage", None)
        prompt_tokens = getattr(usage, "prompt_tokens", None) if usage is not None else None
        completion_tokens = (
            getattr(usage, "completion_tokens", None) if usage is not None else None
        )
        self.calls.append(
            CallUsage(
                attempt=request.attempt,
                input_tokens=int(prompt_tokens) if prompt_tokens is not None else None,
                output_tokens=int(completion_tokens) if completion_tokens is not None else None,
                latency_ms=latency_ms,
            )
        )
        message = response.choices[0].message
        content = getattr(message, "content", None)
        # 思考模式下模型可能在 reasoning_content 里给推理、content 给答案。
        # 只取 content：推理不是答案，拿它去解析会得到「看起来很对」的错东西。
        if content is None:
            raise TransportFailure("响应里没有 content（只有推理内容或空响应）")
        return content

    # ------------------------------------------------------------------ 用量
    def usage_summary(self) -> dict[str, int] | None:
        if not self.calls:
            return None
        with_usage = [call for call in self.calls if call.has_usage]
        return {
            "calls": len(self.calls),
            # 有多少次调用真的带回了用量——没有它，汇总数字无从判断可信度
            "calls_with_usage": len(with_usage),
            "input_tokens": sum(call.input_tokens or 0 for call in with_usage),
            "output_tokens": sum(call.output_tokens or 0 for call in with_usage),
            "latency_ms": sum(call.latency_ms for call in self.calls),
        }


def from_env() -> "OpenAIChatTransport":
    return OpenAIChatTransport(
        model=os.environ.get("ARBITER_MODEL", ""),
        api_key=os.environ.get("ARBITER_API_KEY", ""),
        base_url=os.environ.get("ARBITER_BASE_URL") or None,
        timeout_s=float(os.environ.get("ARBITER_TIMEOUT_S", "60")),
    )
