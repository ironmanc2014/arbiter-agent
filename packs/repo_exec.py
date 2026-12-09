"""仓库执行器：S4a 在仓库域里的实现。

它和 `SubprocessExecutor` 的差别不是「跑什么命令」，而是**绑定从哪来**：

    SubprocessExecutor  ：从 ticket.payload 复制字段
    RepoTestExecutor    ：从本次真正物化出来的基线、真正打上的补丁、真正运行的环境里算

前者只能证明「载荷长这样」，后者才能证明「我测的就是这份东西」。
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Sequence

from arbiter.executor import environment_fingerprint, subprocess_env
from arbiter.models import Receipt, Ticket

from . import repo


class RepoTestExecutor:
    """把「基线 + 补丁」物化到临时目录，跑一次真实测试。"""

    def __init__(self, store: Any, command: Sequence[str], *, timeout_s: float = 60.0) -> None:
        self.store = store
        self.command = tuple(command)
        self.timeout_s = timeout_s
        self._runs = 0
        # 最后一份回执：失败了要能说出「测试究竟报了什么」
        self.last_receipt: Receipt | None = None

    @property
    def runs(self) -> int:
        return self._runs

    def run(
        self, ticket: Ticket, *, bind_fields: Sequence[str], state: Any = None
    ) -> Receipt:
        self._runs += 1
        files = repo.payload_files(ticket.payload)

        with tempfile.TemporaryDirectory(prefix="arbiter-repo-") as tmp:
            worktree = Path(tmp) / "tree"

            # 1) 物化基线：指纹是**从落盘结果反算**的，不是从状态抄的
            baseline_sha = repo.materialize(self.store, worktree, upto_seq=ticket.based_on_version)

            # 2) 整组打补丁（多文件时一次写完，指纹覆盖整组）
            for path, content in files:
                target = worktree / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8", newline="\n")
            patch = repo.patch_sha(files, baseline_sha)

            # 3) 跑
            started = time.perf_counter()
            status, detail = self._execute(worktree)
            duration_ms = int((time.perf_counter() - started) * 1000)

        receipt = Receipt(
            receipt_id=f"rcpt_{ticket.ticket_id}_{self._runs:02d}",
            kind=ticket.receipt_kind,
            binds={
                # 这三个是**结构化绑定**，不是来源不明的副本
                "baseline_tree_sha": baseline_sha,
                "patch_sha256": patch,
                "env_fingerprint": environment_fingerprint(),
            },
            status=status,
            baseline_version=ticket.based_on_version,
            detail=detail[:400],
            duration_ms=duration_ms,
        )
        self.last_receipt = receipt
        return receipt

    def _execute(self, worktree: Path) -> tuple[str, str]:
        try:
            completed = subprocess.run(
                list(self.command),
                cwd=str(worktree),
                capture_output=True,
                timeout=self.timeout_s,
                check=False,
                env=subprocess_env(),
            )
        except subprocess.TimeoutExpired:
            return "timeout", f"测试超过 {self.timeout_s}s 未结束"
        except OSError as exc:
            return "error", f"无法启动测试：{exc}"

        stderr = completed.stderr.decode("utf-8", "replace").strip().splitlines()
        tail = "｜".join(stderr[-2:]) if stderr else f"exit={completed.returncode}"
        return ("pass" if completed.returncode == 0 else "fail"), tail


def unittest_command() -> tuple[str, ...]:
    """测试命令：在物化出来的树里跑 unittest。"""
    return (sys.executable, "-m", "unittest", "discover", "-s", "tests", "-t", ".")
