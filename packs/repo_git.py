"""仓库域的 Git 投影。

它是**投影**，不是权威：SQLite 才是。所以它可以被随时删掉重建，
而「重建得出来」就是它的验收标准。

三条必须成立的性质（对应 TDD 2.8 / ADR-014）：

    R2  能从事实重建        删掉工作区，从日志重放，树指纹必须一致
    R3  完整性锚点在事实层  导出后从磁盘反算指纹，与状态比，不等就 poisoned
    R4  落后可见              游标没追上时有明确状态，不静默
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from arbiter.replay import replay_from_genesis

from . import repo

def force_rmtree(path: Any) -> None:
    """删目录，连 Git 写出的只读对象一起删。

    Windows 上 `.git/objects` 里的文件是只读的，直接 rmtree 会 PermissionError。
    这不是测试技巧——「删掉工作区再重建」是一条正式路径。
    """

    def _on_exc(func: Any, target: str, exc: BaseException) -> None:
        try:
            os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass
        try:
            func(target)
        except OSError:
            pass

    if Path(path).exists():
        shutil.rmtree(path, onexc=_on_exc)


META_DIR = ".arbiter"
META_FILE = "projection.json"


@dataclass(frozen=True, slots=True)
class ProjectionState:
    cursor: int
    tree_sha: str
    status: str  # fresh / lagging / poisoned


class GitWorktreeProjection:
    """把事实层导出成一个真实的 Git 仓库。"""

    name = "git-worktree"

    def __init__(
        self,
        worktree: Path,
        *,
        enabled: bool = True,
        git: Sequence[str] = ("git",),
        pack: Any = repo,
    ) -> None:
        self.worktree = Path(worktree)
        self.enabled = enabled  # 置 False 用来模拟「提交成功但导出前崩溃」
        self.git = tuple(git)
        self.pack = pack

    # ------------------------------------------------------------------ 状态
    @property
    def _meta_path(self) -> Path:
        return self.worktree / META_DIR / META_FILE

    def state(self) -> ProjectionState:
        if not self._meta_path.exists():
            return ProjectionState(cursor=0, tree_sha="", status="fresh")
        data = json.loads(self._meta_path.read_text(encoding="utf-8"))
        return ProjectionState(**data)

    def _save(self, state: ProjectionState) -> None:
        self._meta_path.parent.mkdir(parents=True, exist_ok=True)
        self._meta_path.write_text(
            json.dumps(
                {"cursor": state.cursor, "tree_sha": state.tree_sha, "status": state.status},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    # ------------------------------------------------------------------ 刷新
    def refresh(self, store: Any, events: Sequence[Any] = ()) -> None:
        if not self.enabled:
            return

        head = store.head_seq()
        current = self.state()
        if current.cursor == head and current.status == "fresh":
            return

        actual = repo.materialize(store, self.worktree, upto_seq=head)
        expected = repo.expected_tree_sha(replay_from_genesis(store, self.pack))

        if actual != expected:
            # R3：导出与事实不符。**不静默通过**——记 poisoned 并让调用方看到
            self._save(ProjectionState(cursor=current.cursor, tree_sha=actual, status="poisoned"))
            raise RuntimeError(
                f"导出树与事实不符：导出 {actual[:24]}… / 事实 {expected[:24]}…"
            )

        self._git_commit(head)
        self._save(ProjectionState(cursor=head, tree_sha=expected, status="fresh"))

    # ------------------------------------------------------------------ Git
    def _git(self, *args: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [*self.git, "-C", str(self.worktree), *args],
            capture_output=True,
            check=False,
            timeout=60,
        )

    def _git_commit(self, head: int) -> None:
        if not (self.worktree / ".git").exists():
            self.worktree.mkdir(parents=True, exist_ok=True)
            self._git("init", "-q")
        repo.clean_artifacts(self.worktree)
        self._git("add", "-A")
        # 幂等：没有变化就不提交（否则每次 refresh 都多一个空提交）
        staged = self._git("diff", "--cached", "--quiet")
        if staged.returncode == 0:
            return
        self._git(
            "-c",
            "user.email=arbiter@local",
            "-c",
            "user.name=arbiter",
            "commit",
            "-q",
            "-m",
            f"seq {head}",
        )

    # ------------------------------------------------------------------ 工具
    def rebuild_from_scratch(self, store: Any) -> ProjectionState:
        """删掉整个工作区，从事实层重建。H1 的直接验证方式。"""
        force_rmtree(self.worktree)
        self.worktree.mkdir(parents=True, exist_ok=True)
        self.refresh(store, ())
        return self.state()
