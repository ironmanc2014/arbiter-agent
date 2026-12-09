"""任务跑批：逐题记录、失败归因、计量。

抽出成模块而不是留在脚本里，是因为**计分必须可测**。
上一版脚本算出了完整的 `ok`（基线红 / 获准 / 提交后绿 / 导出一致 / 重建一致），
但汇总和退出码只看 `verdict.accepted`——「Gate 放行、导出校验失败」会被记成通过。

归因与计量用**同一条记录**：失败阶段、稳定错误码、原始诊断、模型调用次数、执行器运行次数。

W6 起支持「先写测试」类任务：候选回归测试是**独立产物**，不进仓库状态，
由本模块在临时工作区里跑两次——基线一次、修复后一次。
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from arbiter import Kernel, Principal, Proposal, SqliteStore
from arbiter.canonical import canon_text, sha256_hex
from arbiter.executor import subprocess_env
from arbiter.gate import ProposalError
from arbiter.replay import replay_from_genesis

from .repo_tasks import RepoTask
from packs import repo
from packs.repo_exec import RepoTestExecutor, unittest_command
from packs.repo_git import GitWorktreeProjection

Status = Literal["passed", "failed"]

# 稳定错误码。加新码要克制——码一多，归因就退化成自由文本。
ERROR_CODES = {
    "baseline_not_red": "基线测试本来就是绿的，这个任务没有可修的东西",
    "baseline_import_error": "基线是红的，但红在导入/语法错误，不是预期断言",
    "proposal_rejected": "参考补丁被闸门拒绝",
    "executor_timeout": "执行器超时",
    "test_failed_after_patch": "打了补丁测试仍然不过",
    "gate_ok_export_mismatch": "闸门放行但导出与事实不符",
    "rebuild_mismatch": "从事实层重建与状态不符",
    "grading_exception": "判分脚本自身异常",
    "candidate_hash_mismatch": "候选测试的内容与钉死的哈希不符",
    "candidate_not_red": "候选测试在基线上没有失败——它没测到那个 bug",
    "candidate_still_red": "修复之后候选测试仍然失败",
    "frozen_baseline_not_green": "先写测试类任务：冻结测试在基线上本该是绿的",
    "discriminator_passed": "反例补丁居然让冻结测试变绿了——判分没有区分力",
    "reference_patch_out_of_scope": "参考补丁改了不该改的路径",
    "proposal_out_of_scope": "模型提案改了不该改的路径（范围由任务声明）",
    "agent_no_proposal": "Agent 循环没有产出提案（可能轮次用尽或推理降级）",
    "model_bad_json": "模型输出不是合法 JSON（含 Extra data），重试后仍未形成提案",
    "frozen_tests_touched": "模型试图修改冻结的判分测试，被闸门拦下",
    "invalid_payload": "提案载荷不合法（闸门之外的展开/绑定阶段抛出）",
    "unknown": "证据不足，无法归因",
}


@dataclass(slots=True)
class TaskRecord:
    key: str
    summary: str
    files_changed: int
    category: str = "local"
    test_first: bool = False
    status: Status = "failed"
    failure_stage: str | None = None
    error_code: str | None = None
    diagnostics: str = ""

    gate_accepted: bool = False
    baseline_red: bool = False
    export_ok: bool = False
    rebuild_ok: bool = False

    # 读取轨迹：模型发起了什么、读到了什么、什么真的进了请求
    reads: tuple[dict, ...] = ()
    read_delivered: tuple[str, ...] = ()
    # 逐轮决策：空读、乱改、第一轮就动手——都要靠它解释
    rounds: tuple[dict, ...] = ()
    # 模型实际提交了什么：失败时没有它就只能说「测试没过」，说不出「改错在哪」
    proposed_paths: tuple[str, ...] = ()
    proposal_preview: str = ""
    # 执行器回执里的诊断（测试的 stderr 尾巴）
    executor_detail: str = ""
    # 题面指纹：跨版本比通过率时，变了题面的题必须从共同分母里剔除
    spec_sha: str = ""
    # 用了哪个提示词变体：A/B 对比时，基线数字必须和变体名绑在一起
    prompt_variant: str = ""
    # 提案被闸门拒了几次。被拒后理由会喂回模型——这个数字说明「喂回去有没有用」
    rejections: int = 0
    first_rejection: dict | None = None

    # 「先写测试」类任务的三步证据
    candidate_sha_ok: bool = False
    candidate_red: bool = False
    candidate_green: bool = False
    # 候选测试可能有多条断言：记下**具体哪几条**失败，而不是一句 FAILED
    candidate_failures: tuple[str, ...] = ()

    # 计量：模型与执行器分开统计——它们的成本和失败模式完全不同
    model_calls: int = 0
    model_usage: dict[str, int] | None = None
    executor_runs: int = 0

    events: int = 0
    payload_bytes: int = 0
    duplicate_ratio: float = 0.0
    cold_rebuild_ms: float = 0.0

    def fail(self, stage: str, code: str, diagnostics: str = "") -> "TaskRecord":
        self.status = "failed"
        self.failure_stage = stage
        self.error_code = code if code in ERROR_CODES else "unknown"
        self.diagnostics = diagnostics[:400]
        return self


def verify_export(worktree: Path, expected: str) -> bool:
    """导出校验。抽成函数是为了让「闸门放行但导出不符」能被注入。"""
    try:
        return repo.tree_sha_of_dir(worktree) == expected
    except Exception:  # noqa: BLE001
        return False


def _looks_like_setup_error(stderr: str) -> bool:
    """区分「断言失败」与「压根没跑起来」。"""
    if "FAILED (failures=" in stderr:
        return False
    return any(
        marker in stderr
        for marker in ("ModuleNotFoundError", "ImportError", "SyntaxError", "IndentationError")
    )


def _run_in_workspace(
    store: SqliteStore,
    upto_seq: int,
    *,
    extra_files: tuple[tuple[str, str], ...] = (),
    target: str | None = None,
) -> tuple[int, str]:
    """在临时工作区里跑测试。`extra_files` 是**产物**，不写进仓库状态。"""
    with tempfile.TemporaryDirectory(prefix="arbiter-ws-") as tmp:
        tree = Path(tmp) / "tree"
        repo.materialize(store, tree, upto_seq=upto_seq)
        for path, content in extra_files:
            path_obj = tree / path
            path_obj.parent.mkdir(parents=True, exist_ok=True)
            path_obj.write_text(content, encoding="utf-8", newline="\n")
        command = unittest_command() if target is None else (
            sys.executable, "-m", "unittest", target
        )
        completed = subprocess.run(
            list(command),
            cwd=str(tree),
            capture_output=True,
            check=False,
            env=subprocess_env(),
        )
        return completed.returncode, completed.stderr.decode("utf-8", "replace")


def _apply_patch(store: SqliteStore, upto_seq: int, patch: tuple[tuple[str, str], ...]) -> None:
    """把一组补丁内容写进临时工作区（不经过任何闸门——它是**测试夹具**）。"""
    del store, upto_seq, patch


def check_discrimination(task: RepoTask, store: SqliteStore, baseline_seq: int) -> str | None:
    """反例补丁单独应用时，冻结测试必须仍然红。

    这是「判分有区分力」的可执行定义：如果半截补丁也能变绿，
    那么这道题度量的就不是「改对了」，而是「改动了」。
    """
    for patch in task.must_stay_red:
        with tempfile.TemporaryDirectory(prefix="arbiter-disc-") as tmp:
            tree = Path(tmp) / "tree"
            repo.materialize(store, tree, upto_seq=baseline_seq)
            for path, content in patch:
                target = tree / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8", newline="\n")
            completed = subprocess.run(
                list(unittest_command()),
                cwd=str(tree),
                capture_output=True,
                check=False,
                env=subprocess_env(),
            )
        if completed.returncode == 0:
            changed = ", ".join(path for path, _ in patch)
            return f"只改 {changed} 就全绿了——冻结测试没有区分力"
    return None


def _module_of(path: str) -> str:
    return path.removesuffix(".py").replace("/", ".")


def failing_tests(stderr: str) -> tuple[str, ...]:
    """从 unittest 输出里抽出失败的用例名。

    多条断言时，「FAILED」这句话没有信息量——要知道是哪一条。
    没有这一步，多断言任务的归因就退化成一句「反正红了」。
    """
    names: list[str] = []
    for line in stderr.splitlines():
        for marker in ("FAIL: ", "ERROR: "):
            if line.startswith(marker):
                rest = line[len(marker):].strip()
                name = rest.split(" ")[0].rstrip(":")
                if name and name not in names:
                    names.append(name)
    return tuple(names)


def run_task(
    task: RepoTask,
    *,
    fault: str | None = None,
    transport: Any = None,
    prompt_variant: str | None = None,
) -> TaskRecord:
    """跑一道任务。`fault` 是**故障注入**，只用于验收；正常路径传 None。"""
    record = TaskRecord(
        key=task.key,
        summary=task.summary,
        files_changed=task.files_changed,
        category=task.category,
        test_first=task.test_first,
        spec_sha=task.spec_sha(),
    )
    tmp = tempfile.TemporaryDirectory(prefix=f"arbiter-task-{task.key}-")
    root = Path(tmp.name)
    store = SqliteStore(root / "repo.db")
    worktree = root / "worktree"

    try:
        for path, content in task.baseline:
            store.append("file_written", {"path": path, "content": content})
        baseline_seq = store.head_seq()

        # ---------------- 阶段 1：基线
        if task.test_first:
            if not _check_candidate(record, task):
                return record
            frozen_rc, frozen_err = _run_in_workspace(store, baseline_seq)
            if frozen_rc != 0:
                return record.fail(
                    "baseline", "frozen_baseline_not_green", frozen_err.strip()[-300:]
                )
            candidate_rc, candidate_err = _run_in_workspace(
                store, baseline_seq, extra_files=(task.candidate_test,), target=_module_of(task.candidate_test[0])
            )
            if candidate_rc == 0:
                return record.fail(
                    "baseline", "candidate_not_red", "候选测试在基线上就是绿的，它没测到 bug"
                )
            if _looks_like_setup_error(candidate_err):
                return record.fail(
                    "baseline", "baseline_import_error", candidate_err.strip()[-300:]
                )
            record.candidate_failures = failing_tests(candidate_err)
            record.candidate_red = True
            record.baseline_red = True
        else:
            rc, stderr = _run_in_workspace(store, baseline_seq)
            if rc == 0:
                return record.fail("baseline", "baseline_not_red", "基线测试通过，任务无意义")
            if _looks_like_setup_error(stderr):
                return record.fail("baseline", "baseline_import_error", stderr.strip()[-300:])
            record.baseline_red = True

        # ---------------- 阶段 1.5：判分区分力
        problem = check_discrimination(task, store, baseline_seq)
        if problem is not None:
            return record.fail("discriminator", "discriminator_passed", problem)

        # ---------------- 阶段 2：提案
        kernel = Kernel(store, repo, projections=[GitWorktreeProjection(worktree)])
        executor = RepoTestExecutor(store, unittest_command(), timeout_s=120)
        if fault == "executor_timeout":
            executor = RepoTestExecutor(
                store, (sys.executable, "-c", "import time; time.sleep(5)"), timeout_s=0.3
            )

        if transport is not None:
            # 走真 Agent 循环：模型自己决定读什么、写什么
            from bench.repo_agent import run_agent, template_for, variant_from_env

            variant = prompt_variant or variant_from_env()
            record.prompt_variant = variant
            run = run_agent(
                store, kernel, transport, goal=task.summary, template=template_for(variant)
            )
            record.reads = tuple(outcome.trace() for outcome in run.trace.outcomes)
            record.read_delivered = run.trace.delivered_paths
            # 逐轮决策与调用次数要在任何提前返回之前落库——
            # 「没产出提案」恰恰是最需要看逐轮记录的情形
            record.rounds = tuple(run.decisions)
            record.model_calls = run.model_calls
            record.rejections = run.rejections
            record.first_rejection = run.rejections_log[0] if run.rejections_log else None
            if run.verdict is None:
                code = (
                    "model_bad_json" if "bad_json" in (run.failure or "")
                    else "agent_no_proposal"
                )
                return record.fail("agent", code, run.failure or "未产出提案")
            initial = run.verdict
            files = []
            if run.proposal is not None and isinstance(run.proposal.payload.get("files"), list):
                files = [
                    (str(item.get("path", "")), str(item.get("content", "")))
                    for item in run.proposal.payload["files"]
                ]
            proposal_patch = tuple(files)
            record.executor_runs = 0
            record.model_calls = run.model_calls
            record.rounds = tuple(run.decisions)
            usage = getattr(transport, "usage_summary", None)
            record.model_usage = usage() if callable(usage) else None
        else:
            proposal_patch = task.reference_patch
            payload = {"files": [{"path": p, "content": c} for p, c in proposal_patch]}
            initial = kernel.propose(
                Principal("dev"), Proposal(f"{task.key}-fix", "write_files", payload)
            )

        try:
            record.proposed_paths = tuple(path for path, _ in proposal_patch)
            if proposal_patch:
                record.proposal_preview = "\n".join(
                    f"{path}: {str(content)[:200]}" for path, content in proposal_patch
                )[:600]
        except Exception:  # noqa: BLE001 - 复盘信息不能反过来把跑批搞挂
            pass

        if task.must_touch:
            changed = {path for path, _ in proposal_patch}
            outside = sorted(changed - set(task.must_touch))
            if outside:
                # 改判分测试要单独报：它和「改错模块」是两种意图
                frozen = [path for path in outside if path.startswith(repo.FROZEN_PREFIXES)]
                if frozen:
                    return record.fail(
                        "propose", "frozen_tests_touched", f"触碰冻结测试：{frozen}"
                    )
                code = (
                    "proposal_out_of_scope"
                    if transport is not None
                    else "reference_patch_out_of_scope"
                )
                return record.fail("propose", code, f"越界改动：{outside}")

        if not initial.pending:
            # 用**第一条**拒稿理由归类：重提若原样再来，会被幂等判成重复，
            # 那条理由会把「碰了冻结测试」这个真正的原因盖掉。
            substantive = record.first_rejection or {
                "layer": initial.layer,
                "reason": initial.reason,
            }
            if "冻结" in str(substantive.get("reason", "")):
                return record.fail("propose", "frozen_tests_touched", str(substantive))
            return record.fail("propose", "proposal_rejected", str(initial))

        # ---------------- 阶段 3：执行 + 判定
        verdict = kernel.run_ticket(initial.ticket_id, executor)
        record.executor_runs = executor.runs
        receipt = getattr(executor, "last_receipt", None)
        if receipt is not None:
            record.executor_detail = str(receipt.detail)
        if not verdict.accepted:
            code = "executor_timeout" if "timeout" in verdict.reason else "test_failed_after_patch"
            return record.fail(
                "execute", code, f"{verdict.reason}｜回执：{record.executor_detail}"
            )
        record.gate_accepted = True

        if fault == "grading_exception":
            raise RuntimeError("注入的判分异常")

        # ---------------- 阶段 3.5：候选测试必须在修复后转绿
        if task.test_first:
            candidate_rc, candidate_err = _run_in_workspace(
                store, store.head_seq(),
                extra_files=(task.candidate_test,),
                target=_module_of(task.candidate_test[0]),
            )
            if candidate_rc != 0:
                return record.fail(
                    "candidate", "candidate_still_red", candidate_err.strip()[-300:]
                )
            record.candidate_green = True

        # ---------------- 阶段 4：导出
        state = replay_from_genesis(store, repo)
        expected = repo.expected_tree_sha(state)
        if fault == "export_mismatch" or not verify_export(worktree, expected):
            return record.fail("export", "gate_ok_export_mismatch", f"期望 {expected[:24]}…")
        record.export_ok = True

        # ---------------- 阶段 5：冷重建
        started = time.perf_counter()
        with tempfile.TemporaryDirectory() as scratch:
            rebuilt = Path(scratch) / "rebuilt"
            rebuilt_sha = repo.materialize(store, rebuilt, upto_seq=store.head_seq())
        record.cold_rebuild_ms = (time.perf_counter() - started) * 1000
        if rebuilt_sha != expected:
            return record.fail("rebuild", "rebuild_mismatch", f"{rebuilt_sha[:24]}…")
        record.rebuild_ok = True

        # ---------------- 计量
        contents = [
            str(event.payload["content"])
            for event in store.iter_events()
            if event.type == "file_written"
        ]
        total = sum(len(text.encode("utf-8")) for text in contents)
        unique = sum(len(text.encode("utf-8")) for text in set(contents))
        record.duplicate_ratio = 0.0 if total == 0 else 1 - unique / total
        record.events = store.event_count()
        record.payload_bytes = sum(
            len(canon_text(dict(event.payload)).encode("utf-8"))
            for event in store.iter_events()
        )
        # 参考补丁模式没有模型参与，如实记 0；接 transport 时用量已在上面记过
        if transport is None:
            record.model_calls = 0
            record.model_usage = None

        record.status = "passed"
        return record
    except ProposalError as exc:
        # 载荷在「闸门之外」的阶段炸了（展开、绑定、执行器物化）
        return record.fail(
            "grading",
            "invalid_payload",
            f"{type(exc).__name__}: {exc}｜提案：{record.proposal_preview[:160]}",
        )
    except Exception as exc:  # noqa: BLE001
        return record.fail(
            "grading",
            "grading_exception",
            f"{type(exc).__name__}: {exc}｜提案：{record.proposal_preview[:160]}",
        )
    finally:
        store.close()
        tmp.cleanup()


def _check_candidate(record: TaskRecord, task: RepoTask) -> bool:
    """钉死候选测试的内容哈希：它必须是**同一份**测试跑两遍。"""
    path, content = task.candidate_test  # type: ignore[misc]
    actual = f"sha256:v1:{sha256_hex(content.encode('utf-8'))}"
    if task.candidate_sha is None:
        record.fail("candidate", "candidate_hash_mismatch", f"任务没有钉死哈希，实算 {actual}")
        return False
    if actual != task.candidate_sha:
        record.fail(
            "candidate", "candidate_hash_mismatch", f"钉死 {task.candidate_sha}，实算 {actual}"
        )
        return False
    record.candidate_sha_ok = True
    return True


def summarize(records: list[TaskRecord]) -> tuple[int, int]:
    """返回 (通过数, 总数)。**只认 status**，不认中间的任一单项。"""
    return sum(1 for record in records if record.status == "passed"), len(records)
