"""脚本化的模型传输层。

真实 API 接不上时，用它把 Reasoner 的**处理路径**跑通：
坏 JSON、超时、结构不对、引用越界——这些都是真实会遇到的分支，
而不是为了测试硬造的边界。

它只实现 `ModelTransport.complete`，所以换成真实客户端时，Reasoner 一行都不用改。
"""

from __future__ import annotations

import json
from typing import Any, Sequence

from arbiter.reasoner import ModelRequest, TransportFailure, TransportTimeout


class ScriptedTransport:
    """按脚本逐次返回。脚本元素可以是字符串（响应）或异常实例（抛出）。"""

    def __init__(self, script: Sequence[str | BaseException]) -> None:
        self._script = list(script)
        self.requests: list[ModelRequest] = []
        self.calls = 0

    def complete(self, request: ModelRequest) -> str:
        self.calls += 1
        self.requests.append(request)
        if not self._script:
            raise TransportFailure("脚本已经用完了（这本身就是一种传输层故障）")
        item = self._script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    @property
    def remaining(self) -> int:
        return len(self._script)


def ok_response(
    proposal_type: str,
    payload: dict[str, Any],
    evidence: Sequence[str] = (),
    *,
    proposal_id: str | None = None,
    narrative: str | None = None,
) -> str:
    body: dict[str, Any] = {
        "type": proposal_type,
        "payload": payload,
        "evidence": list(evidence),
    }
    if proposal_id:
        body["proposal_id"] = proposal_id
    if narrative:
        body["narrative"] = narrative
    return json.dumps(body, ensure_ascii=False)


BAD_JSON = '{"type": "deposit", "payload": {'
TIMEOUT = TransportTimeout("模型端超过 30s 未返回")
CONNECTION_LOST = TransportFailure("连接被重置")
