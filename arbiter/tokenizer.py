"""Token 计数。

预算的**绝对数**必须来自真实分词器，不能来自「四个字符一个 token」。
用估算值设定默认预算，等于把一个未测量的数字写进产品——本项目已经因此被批评过一次。

两个编码都留着：
    o200k_base  —— 主计数（现代 BPE）
    cl100k_base —— 敏感性对照，看结论会不会因为换分词器而翻转

换目标模型（Claude / DeepSeek / Qwen）后绝对数会变，但**段落占比与增长斜率**基本稳定。
实测偏差 7.4%–17.7%（见 `docs/W3-budget-probe.md`），所以默认值必须按模型复核。
"""

from __future__ import annotations

import re
from typing import Protocol


class Counter(Protocol):
    name: str

    def count(self, text: str) -> int: ...


class TiktokenCounter:
    """真实 BPE 分词。

    `disallowed_special=()` 是必须的：否则文本里出现 `<|endoftext|>` 这类字面量会直接抛异常，
    而我们的历史里完全可能出现用户写的任意字符串。
    """

    def __init__(self, encoding: str = "o200k_base") -> None:
        import tiktoken

        self._enc = tiktoken.get_encoding(encoding)
        self.name = encoding

    def count(self, text: str) -> int:
        if not text:
            return 0
        return len(self._enc.encode(text, disallowed_special=()))


_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uff00-\uffef]")


class HeuristicCounter:
    """离线兜底。**未校准**，只能用于相对比较。

    CJK 按 1 token，其余按 3.6 字符 1 token。它大概率高估 CJK
    （现代 BPE 对高频汉字常能压到 0.8–1.2），所以拿它设预算会偏保守。
    """

    name = "heuristic(uncalibrated)"

    def count(self, text: str) -> int:
        if not text:
            return 0
        cjk = len(_CJK.findall(text))
        rest = len(text) - cjk
        return cjk + (rest + 3) // 4


_CACHE: dict[str, Counter | None] = {}


def _try_tiktoken(encoding: str) -> Counter | None:
    if encoding not in _CACHE:
        try:
            _CACHE[encoding] = TiktokenCounter(encoding)
        except Exception:  # noqa: BLE001 - 无网络 / 未安装都走这里
            _CACHE[encoding] = None
    return _CACHE[encoding]


def load_counters() -> tuple[Counter, Counter | None]:
    """返回 (主计数, 对照计数)。分词器不可用时退回启发式，接口不变。"""
    primary = _try_tiktoken("o200k_base") or HeuristicCounter()
    return primary, _try_tiktoken("cl100k_base")


def default_counter() -> Counter:
    return load_counters()[0]
