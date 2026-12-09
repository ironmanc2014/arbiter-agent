"""服务端维护的模型别名和凭据。客户端只能选择已登记的别名。"""

from __future__ import annotations

import asyncio
import os
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, StringConstraints, TypeAdapter, ValidationError

from .citation import OpsError

ModelAlias = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")]


class ModelEndpoint(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    model: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    base_url: HttpUrl
    api_key_env: Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")] | None = None
    timeout_s: float = Field(default=30, gt=0, allow_inf_nan=False)

    def _key(self) -> str:
        if self.api_key_env:
            key = os.environ.get(self.api_key_env)
        elif self.base_url.host in {"localhost", "127.0.0.1", "[::1]"}:
            key = "local"
        else:
            key = os.environ.get("ARBITER_API_KEY") or os.environ.get("OPENAI_API_KEY")
        if not key:
            raise OpsError("model_unconfigured", "模型端点缺少服务端凭据")
        return key

    def open_client(self):
        from openai import OpenAI

        return OpenAI(api_key=self._key(), base_url=str(self.base_url), timeout=self.timeout_s, max_retries=0)

    @contextmanager
    def open_review_model(self):
        from langchain_openai import ChatOpenAI

        chat = ChatOpenAI(
            model=self.model, api_key=self._key(), base_url=str(self.base_url),
            timeout=self.timeout_s, max_retries=0, temperature=0, use_responses_api=False,
        )
        try:
            yield chat
        finally:
            try:
                chat.root_client.close()
            finally:
                asyncio.run(chat.root_async_client.close())


@dataclass(frozen=True, slots=True)
class ModelCatalog:
    endpoints: dict[str, ModelEndpoint]
    default: str

    @classmethod
    def from_env(cls) -> ModelCatalog:
        try:
            endpoints = TypeAdapter(dict[ModelAlias, ModelEndpoint]).validate_json(
                os.environ.get("ARBITER_MODELS_JSON", "{}")
            )
        except ValidationError:
            raise ValueError("ARBITER_MODELS_JSON 模型配置格式有误") from None
        if "demo" in endpoints:
            raise ValueError("demo 是内置演示模型的保留名称")
        default = os.environ.get("ARBITER_DEFAULT_MODEL", "demo")
        if default != "demo" and default not in endpoints:
            raise ValueError("ARBITER_DEFAULT_MODEL 指向未登记的模型")
        return cls(endpoints, default)

    def resolve(self, requested: str | None) -> str:
        alias = requested if requested is not None else self.default
        if alias != "demo" and alias not in self.endpoints:
            raise OpsError("unknown_model", "请选择已登记的模型")
        return alias

    def public(self) -> dict:
        return {
            "default": self.default,
            "models": [
                {"id": "demo", "mode": "scripted"},
                *({"id": alias, "mode": "openai_compatible"} for alias in self.endpoints),
            ],
        }
