"""Executor —— S4a：把一张待执行票据变成一份**绑定回执**。

三种结果走同一条路：成功、检查失败、执行超时。它们不是三个分支，
而是三份不同 `status` 的回执——**判定权仍然只在 S4b**。

这个区分很重要：如果超时由执行器直接判「拒绝」，那 S4b 的裁决权就被绕过了，
「准入只有一个关卡」这句话也就不再成立。
"""

from __future__ import annotations

import json
import os
import platform
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Any, Protocol, Sequence

from .models import Receipt, Ticket


@dataclass(frozen=True, slots=True)
class CheckSpec:
    """一次受控检查的完整定义。

    对 ledger 演练域来说是一段校验脚本；对仓库域来说就是
    `git apply` + `pytest`——**同一个插槽**，只是 command 不同。
    """

    command: tuple[str, ...]
    timeout_s: float = 5.0


class Executor(Protocol):
    @property
    def runs(self) -> int:
        return self._runs

    def run(self, ticket: Ticket, *, bind_fields: Sequence[str]) -> Receipt: ...


# 子进程一律显式 UTF-8：Windows 默认代码页会让中文源码/输出在子进程里错乱，
# 而这种错乱看起来像「测试失败」，实际是编码问题。
SUBPROCESS_ENV = {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}


def subprocess_env() -> dict[str, str]:
    return {**os.environ, **SUBPROCESS_ENV}


def environment_fingerprint() -> str:
    """环境指纹。回执必须绑定它，否则「在另一个环境里跑出来的通过」会被当成这次的通过。"""
    return f"py{sys.version_info.major}.{sys.version_info.minor}|{platform.system().lower()}|{platform.machine()}"


class SubprocessExecutor:
    """真跑一个子进程，把退出码、超时、stderr 尾部收进回执。"""

    def __init__(self, spec: CheckSpec, *, env: str | None = None) -> None:
        self.spec = spec
        self.env = env or environment_fingerprint()
        self._runs = 0

    @property
    def runs(self) -> int:
        return self._runs

    def run(
        self, ticket: Ticket, *, bind_fields: Sequence[str], state: Any = None
    ) -> Receipt:
        self._runs += 1
        payload = json.dumps(dict(ticket.payload), ensure_ascii=False, sort_keys=True)
        binds = {field: ticket.payload.get(field) for field in bind_fields}

        started = time.perf_counter()
        status, detail = self._execute(payload)
        duration_ms = int((time.perf_counter() - started) * 1000)

        return Receipt(
            receipt_id=f"rcpt_{ticket.ticket_id}_{self._runs:02d}",
            kind=ticket.receipt_kind,
            binds=binds,
            status=status,
            baseline_version=ticket.based_on_version,
            detail=f"env={self.env}｜{detail}"[:400],
            duration_ms=duration_ms,
        )

    def _execute(self, payload: str) -> tuple[str, str]:
        try:
            completed = subprocess.run(
                list(self.spec.command),
                input=payload.encode("utf-8"),
                capture_output=True,
                timeout=self.spec.timeout_s,
                check=False,
                env=subprocess_env(),
            )
        except subprocess.TimeoutExpired:
            return "timeout", f"超过 {self.spec.timeout_s}s 未返回"
        except OSError as exc:  # 命令不存在、无执行权限
            return "error", f"无法执行：{exc}"

        tail = completed.stderr.decode("utf-8", "replace").strip().splitlines()
        detail = tail[-1] if tail else f"exit={completed.returncode}"
        return ("pass" if completed.returncode == 0 else "fail"), detail
