"""归一化序列化 —— 状态哈希与事件 payload 哈希的**唯一入口**。

为什么需要它：`json.dumps` 的默认行为不保证跨平台、跨版本、跨 locale 的字节一致性
（空格、键顺序、浮点表示、非 ASCII 转义）。用一个不确定的函数去证明确定性，是自欺。

规则（改动任何一条都必须递增 HASH_VERSION，否则历史锚点全部失效且无法解释）：

* 键按**码位**排序，与 dict 插入顺序、`PYTHONHASHSEED`、locale 无关
* 禁止 `float`：没有跨平台可复现的规范化表示
* 键必须是 `str`
* 输出是 UTF-8 字节，不依赖平台默认编码或换行

对应 TDD 2.7「两个前提」第 1 条。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

HASH_VERSION = "v1"


class CanonicalError(TypeError):
    """值无法进入哈希域。"""


def _encode(value: Any) -> str:  # noqa: C901 - 分支即协议，拆开更难读
    if value is None:
        return "null"
    # bool 必须在 int 之前判断：Python 里 bool 是 int 的子类
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        raise CanonicalError(
            "float 不允许进入哈希域："
            "它没有跨平台可复现的规范化表示。请改用 int、分数对，或定点整数。"
        )
    if isinstance(value, str):
        # ensure_ascii=False：UTF-8 原样输出，避免 \uXXXX 与原始字节两种表示并存
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_encode(item) for item in value) + "]"
    if isinstance(value, dict):
        for key in value:
            if not isinstance(key, str):
                raise CanonicalError(f"键必须是 str，得到 {type(key).__name__}")
        return (
            "{"
            + ",".join(
                f"{json.dumps(key, ensure_ascii=False)}:{_encode(value[key])}"
                for key in sorted(value)
            )
            + "}"
        )
    raise CanonicalError(f"不支持的类型：{type(value).__name__}")


def canon(value: Any) -> bytes:
    """返回规范化后的 UTF-8 字节。"""
    return _encode(value).encode("utf-8")


def canon_text(value: Any) -> str:
    """返回规范化后的字符串（写进 SQLite 的形态）。"""
    return _encode(value)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def state_hash(value: Any) -> str:
    """状态指纹。带版本前缀，便于日后换规范时一眼看出是新旧哪一套。"""
    return f"sha256:{HASH_VERSION}:{sha256_hex(canon(value))}"


def payload_hash(value: Any) -> str:
    """事件 payload 指纹。与 state_hash 共用同一套规则，避免两套方言。"""
    return f"sha256:{HASH_VERSION}:{sha256_hex(canon(value))}"
