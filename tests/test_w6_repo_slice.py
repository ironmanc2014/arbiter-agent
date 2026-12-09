"""W6 首片 · 三条可证伪的假设。

    H1  仓库基线能脱离 Git 工作区，从事实层重建
    H2  回执能证明「实际被测的是什么」
    H3  Git 投影能接进现有提交后流程（无需通用注册接口）

每条都用「什么情况下这条假设会被证伪」来定义，而不是「我实现了什么」。
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from arbiter import Kernel, Principal, Proposal, SqliteStore
from arbiter.models import Receipt
from packs import repo
from packs.repo_exec import RepoTestExecutor, unittest_command
from packs.repo_git import GitWorktreeProjection, force_rmtree

BUGGY = "def add(a, b):\n    return a - b\n"
FIXED = "def add(a, b):\n    return a + b\n"
TEST = (
    "import unittest\n\n"
    "from src.calc import add\n\n\n"
    "class CalcTests(unittest.TestCase):\n"
    "    def test_add(self):\n"
    "        self.assertEqual(add(2, 3), 5)\n"
)
INIT = "# package marker\n"


class RepoSliceTestCase(unittest.TestCase):
    """一个最小的仓库：一个错函数、一个会红的测试、一份修好它的补丁。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="arbiter-w6-")
        self.root = Path(self._tmp.name)
        self.store = SqliteStore(self.root / "repo.db")
        self.worktree = self.root / "worktree"
        self.dev = Principal("dev")

        # 引导：初始导入走系统路径（不计入准入），与 W1/W2 的约定一致
        for path, content in (
            ("src/__init__.py", INIT),
            ("tests/__init__.py", INIT),
            ("src/calc.py", BUGGY),
            ("tests/test_calc.py", TEST),
        ):
            self.store.append("file_written", {"path": path, "content": content})

        self.projection = GitWorktreeProjection(self.worktree)
        self.kernel = Kernel(self.store, repo, projections=[self.projection])
        self.executor = RepoTestExecutor(self.store, unittest_command(), timeout_s=120)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    # ---- 工具
    def propose_fix(self, content: str = FIXED) -> str:
        verdict = self.kernel.propose(
            self.dev, Proposal("fix_1", "write_file", {"path": "src/calc.py", "content": content})
        )
        self.assertTrue(verdict.pending, str(verdict))
        return verdict.ticket_id

    def run_baseline_tests(self) -> int:
        """在**未打补丁**的基线上跑一次，确认它确实是红的。"""
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp) / "baseline"
            repo.materialize(self.store, tree, upto_seq=self.kernel.state().version)
            completed = subprocess.run(
                list(unittest_command()), cwd=str(tree), capture_output=True, check=False
            )
            return completed.returncode


class H1BaselineRebuildsWithoutGit(RepoSliceTestCase):
    """H1 证伪条件：重建出的树哈希与提交时不符；或重建必须依赖 Git 对象库。"""

    def test_state_alone_rebuilds_the_tree(self) -> None:
        ticket_id = self.propose_fix()
        verdict = self.kernel.run_ticket(ticket_id, self.executor)
        self.assertTrue(verdict.accepted, str(verdict))

        state = self.kernel.state()
        expected = repo.expected_tree_sha(state)

        # 把整个工作区删掉（连同 .git），只留 SQLite
        force_rmtree(self.worktree)
        self.assertFalse(self.worktree.exists())

        rebuilt_dir = self.root / "rebuilt"
        actual = repo.materialize(self.store, rebuilt_dir, upto_seq=self.store.head_seq())

        self.assertEqual(actual, expected, "从事实层重建出的树与状态不符")
        self.assertEqual(repo.tree_sha_of_dir(rebuilt_dir), expected, "落盘结果与指纹不符")
        self.assertEqual(
            (rebuilt_dir / "src" / "calc.py").read_text(encoding="utf-8"), FIXED
        )
        self.assertFalse((rebuilt_dir / ".git").exists(), "重建不该依赖 Git 对象库")

    def test_rebuild_from_scratch_matches(self) -> None:
        """投影自己的 rebuild 路径：删掉工作区，从日志重放。"""
        ticket_id = self.propose_fix()
        self.assertTrue(self.kernel.run_ticket(ticket_id, self.executor).accepted)

        before = self.projection.state()
        after = self.projection.rebuild_from_scratch(self.store)

        self.assertEqual(after.status, "fresh")
        self.assertEqual(after.cursor, self.store.head_seq())
        self.assertEqual(after.tree_sha, before.tree_sha, "重建后的树指纹变了")


class H2ReceiptProvesWhatWasTested(RepoSliceTestCase):
    """H2 证伪条件：把回执的 patch 绑定换成另一份补丁，系统仍然接受。"""

    def test_baseline_is_actually_red(self) -> None:
        """先确认这个测试有意义：不打补丁它必须是红的。"""
        self.assertNotEqual(self.run_baseline_tests(), 0, "基线测试本来就是绿的，用例失去意义")

    def test_honest_receipt_passes(self) -> None:
        ticket_id = self.propose_fix()
        ticket = self.store.get_ticket(ticket_id)
        receipt = self.executor.run(ticket, bind_fields=("baseline_tree_sha", "patch_sha256"))

        self.assertEqual(receipt.status, "pass", receipt.detail)
        self.assertEqual(receipt.binds["baseline_tree_sha"], repo.expected_tree_sha(self.kernel.state()))
        self.assertIn("env_fingerprint", receipt.binds, "环境指纹必须是结构化绑定，不是一句备注")

        verdict = self.kernel.attach_receipt(ticket_id, receipt)
        self.assertTrue(verdict.accepted, str(verdict))

    def test_misbound_receipt_is_rejected(self) -> None:
        """补丁确实通过了测试，但回执声称的是**另一份补丁**。"""
        ticket_id = self.propose_fix()
        ticket = self.store.get_ticket(ticket_id)
        honest = self.executor.run(ticket, bind_fields=("baseline_tree_sha", "patch_sha256"))
        self.assertEqual(honest.status, "pass")

        events_before = self.store.event_count()
        forged = Receipt(
            receipt_id="rcpt_forged",
            kind=honest.kind,
            binds={**dict(honest.binds), "patch_sha256": "sha256:v1:deadbeef"},
            status="pass",
            baseline_version=honest.baseline_version,
            detail=honest.detail,
        )

        verdict = self.kernel.attach_receipt(ticket_id, forged)

        self.assertTrue(verdict.rejected, str(verdict))
        self.assertEqual(verdict.layer, "s4a")
        self.assertIn("patch_sha256", verdict.reason)
        self.assertEqual(self.store.event_count(), events_before, "错绑却写了业务事件")

    def test_misbound_baseline_is_also_rejected(self) -> None:
        ticket_id = self.propose_fix()
        ticket = self.store.get_ticket(ticket_id)
        honest = self.executor.run(ticket, bind_fields=("baseline_tree_sha", "patch_sha256"))

        forged = Receipt(
            receipt_id="rcpt_forged2",
            kind=honest.kind,
            binds={**dict(honest.binds), "baseline_tree_sha": "sha256:v1:cafe"},
            status="pass",
            baseline_version=honest.baseline_version,
        )
        verdict = self.kernel.attach_receipt(ticket_id, forged)
        self.assertTrue(verdict.rejected, str(verdict))
        self.assertIn("baseline_tree_sha", verdict.reason)


class H3ProjectionFitsCommitPath(RepoSliceTestCase):
    """H3 证伪条件：为接 Git 必须改内核的投影路径。"""

    def test_projection_is_wired_into_commit(self) -> None:
        """正常提交之后，工作区**自动**跟上——不需要调用方额外做什么。"""
        self.assertFalse((self.worktree / "src" / "calc.py").exists())

        ticket_id = self.propose_fix()
        self.assertTrue(self.kernel.run_ticket(ticket_id, self.executor).accepted)

        self.assertEqual(self.projection.state().cursor, self.store.head_seq())
        self.assertEqual(self.projection.state().status, "fresh")
        self.assertEqual(
            (self.worktree / "src" / "calc.py").read_text(encoding="utf-8"), FIXED
        )
        self.assertTrue((self.worktree / ".git").exists())

    def test_restart_catches_up_after_missed_export(self) -> None:
        """提交成功、导出前崩溃：重启后必须追上游标，并校验树哈希。"""
        ticket_id = self.propose_fix()
        self.assertTrue(self.kernel.run_ticket(ticket_id, self.executor).accepted)
        exported_cursor = self.projection.state().cursor

        # 模拟崩溃：后续提交照常落盘，但不再导出
        self.projection.enabled = False
        second = self.kernel.propose(
            self.dev,
            Proposal("fix_2", "write_file", {"path": "src/calc.py", "content": FIXED + "# v2\n"}),
        )
        self.assertTrue(second.pending, str(second))
        self.assertTrue(self.kernel.run_ticket(second.ticket_id, self.executor).accepted)

        self.assertLess(exported_cursor, self.store.head_seq(), "崩溃窗口没有被制造出来")
        stale = self.projection.state()
        self.assertLess(stale.cursor, self.store.head_seq(), "游标本应落后")

        # 「重启」：新的投影实例从磁盘读回旧游标，补导出
        revived = GitWorktreeProjection(self.worktree)
        self.assertEqual(revived.state().cursor, stale.cursor, "游标应跨重启保留")
        revived.refresh(self.store)

        caught_up = revived.state()
        self.assertEqual(caught_up.cursor, self.store.head_seq())
        self.assertEqual(caught_up.status, "fresh")
        self.assertEqual(
            caught_up.tree_sha, repo.expected_tree_sha(self.kernel.state()), "追赶后的树与事实不符"
        )
        self.assertIn("# v2", (self.worktree / "src" / "calc.py").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
