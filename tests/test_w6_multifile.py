"""W6 · 多文件补丁的三条验收 + 判分测试冻结。

三条（对应用户给的口径）：

    1. 交换输入顺序得到同一指纹
    2. 第二个文件错绑时，**零文件落盘**
    3. 正确回执通过后两个文件一起提交，重放与 Git 导出一致

外加两条支撑性的：只改一个文件必须仍然是红的（否则这题不需要多文件），
以及提案碰判分测试必须被拒。
"""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from arbiter import Kernel, Principal, Proposal, SqliteStore
from arbiter.models import Receipt
from bench.repo_tasks import CALC_TWO_FILES, CALC_TWO_FILES_HALF
from packs import repo
from packs.repo_exec import RepoTestExecutor, unittest_command
from packs.repo_git import GitWorktreeProjection


class MultiFileCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="arbiter-w6m-")
        self.root = Path(self._tmp.name)
        self.store = SqliteStore(self.root / "repo.db")
        self.worktree = self.root / "worktree"
        self.dev = Principal("dev")
        self.task = CALC_TWO_FILES

        for path, content in self.task.baseline:
            self.store.append("file_written", {"path": path, "content": content})

        self.baseline_tree = repo.expected_tree_sha(self.kernel_state())
        self.projection = GitWorktreeProjection(self.worktree)
        self.kernel = Kernel(self.store, repo, projections=[self.projection])
        self.executor = RepoTestExecutor(self.store, unittest_command(), timeout_s=120)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    # ---- 工具
    def kernel_state(self):
        from arbiter.replay import replay_from_genesis

        return replay_from_genesis(self.store, repo)

    def payload(self, patch) -> dict:
        return {"files": [{"path": p, "content": c} for p, c in patch]}

    def propose(self, patch, proposal_id: str = "p1"):
        return self.kernel.propose(
            self.dev, Proposal(proposal_id, "write_files", self.payload(patch))
        )

    def run_tests_in(self, directory: Path) -> int:
        completed = subprocess.run(
            list(unittest_command()), cwd=str(directory), capture_output=True, check=False
        )
        return completed.returncode

    def assert_still_red(self, patch) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp) / "tree"
            repo.materialize(self.store, tree, upto_seq=self.store.head_seq())
            for path, content in patch:
                target = tree / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8", newline="\n")
            self.assertNotEqual(self.run_tests_in(tree), 0, "这份补丁居然能过测试")


class FingerprintTests(MultiFileCase):
    def test_order_does_not_change_the_fingerprint(self) -> None:
        """交换输入顺序，指纹必须一样——否则同一份补丁会有多个合法身份。"""
        files = self.task.reference_patch
        reversed_files = tuple(reversed(files))

        self.assertEqual(
            repo.patch_sha(files, self.baseline_tree),
            repo.patch_sha(reversed_files, self.baseline_tree),
        )

        spec = repo.PROPOSAL_SPECS["write_files"]
        state = self.kernel_state()
        self.assertEqual(
            spec.derive_binds(self.payload(files), state),
            spec.derive_binds(self.payload(reversed_files), state),
        )

    def test_different_baseline_changes_the_fingerprint(self) -> None:
        """同一份内容打在不同基线上，是两份不同的补丁。"""
        files = self.task.reference_patch
        self.assertNotEqual(
            repo.patch_sha(files, "sha256:v1:base-a"),
            repo.patch_sha(files, "sha256:v1:base-b"),
        )


class MultiFileCommitTests(MultiFileCase):
    def test_partial_patch_is_still_red(self) -> None:
        """只改一个文件活不下来——所以这题确实需要同时改两个文件。"""
        self.assert_still_red(CALC_TWO_FILES_HALF)

    def test_second_file_misbound_writes_nothing(self) -> None:
        """两个文件都真的改对了，但回执声称的只是**第一个文件**的指纹。"""
        verdict = self.propose(self.task.reference_patch)
        self.assertTrue(verdict.pending, str(verdict))

        ticket = self.store.get_ticket(verdict.ticket_id)
        honest = self.executor.run(ticket, bind_fields=("baseline_tree_sha", "patch_sha256"))
        self.assertEqual(honest.status, "pass", honest.detail)

        half_sha = repo.patch_sha(CALC_TWO_FILES_HALF, self.baseline_tree)
        forged = Receipt(
            receipt_id="rcpt_half",
            kind=honest.kind,
            binds={**dict(honest.binds), "patch_sha256": half_sha},
            status="pass",
            baseline_version=honest.baseline_version,
        )

        events_before = self.store.event_count()
        result = self.kernel.attach_receipt(verdict.ticket_id, forged)

        self.assertTrue(result.rejected, str(result))
        self.assertEqual(result.layer, "s4a")
        self.assertIn("patch_sha256", result.reason)
        self.assertEqual(self.store.event_count(), events_before, "错绑却写了事件")
        self.assertEqual(
            repo.expected_tree_sha(self.kernel_state()), self.baseline_tree, "错绑却改了文件树"
        )

    def test_both_files_commit_together(self) -> None:
        verdict = self.propose(self.task.reference_patch)
        self.assertTrue(verdict.pending, str(verdict))

        events_before = self.store.event_count()
        result = self.kernel.run_ticket(verdict.ticket_id, self.executor)

        self.assertTrue(result.accepted, str(result))
        self.assertEqual(self.store.event_count(), events_before + 2, "两个文件应各产生一条事件")

        state = self.kernel_state()
        self.assertNotEqual(repo.expected_tree_sha(state), self.baseline_tree)
        for path, content in self.task.reference_patch:
            self.assertEqual(state.sha_of(path), repo.blob_sha(content), f"{path} 未落盘")

        # 重放与 Git 导出一致
        replayed = self.root / "replayed"
        self.assertEqual(
            repo.materialize(self.store, replayed, upto_seq=self.store.head_seq()),
            repo.expected_tree_sha(state),
        )
        self.assertEqual(
            repo.tree_sha_of_dir(self.worktree), repo.expected_tree_sha(state), "Git 导出与事实不符"
        )
        self.assertEqual(self.run_tests_in(self.worktree), 0, "提交后工作区测试应当是绿的")


class FrozenTestsTests(MultiFileCase):
    def test_proposal_touching_grading_tests_is_rejected(self) -> None:
        """判分标准不能在被测过程中移动。"""
        tampered = (
            ("src/calc.py", "def add(a, b):\n    return a + b\n"),
            ("tests/test_calc.py", "import unittest\n\n\nclass T(unittest.TestCase):\n    pass\n"),
        )
        events_before = self.store.event_count()

        verdict = self.propose(tampered)

        self.assertTrue(verdict.rejected, str(verdict))
        self.assertEqual(verdict.layer, "s0")
        self.assertIn("冻结", verdict.reason)
        self.assertEqual(self.store.event_count(), events_before)


if __name__ == "__main__":
    unittest.main()
