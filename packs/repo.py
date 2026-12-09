"""`pack_repo` —— 仓库域（W6 首个切片）。

只做一条完整链路：改一个文件 → 跑一次真实测试 → 生成绑定回执 → 提交 → 导出到 Git 工作区。

三条刻意保持的性质：

1. **状态里只有 `path → sha256`，没有文件内容。**
   内容在事实层（`file_written` 事件）。所以「重建工作区」= 扫日志，不依赖 Git 对象库。
2. **补丁的指纹由（路径 + 内容 + 基线树）算出**，不是从载荷里抄。
   回执必须对上这个推导值——这是错绑能被查出来的前提。
3. **不 import Git。** 导出是投影的事（`packs/repo_git.py`），域包只管事实。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

from arbiter.canonical import sha256_hex, state_hash as _state_hash
from arbiter.gate import ProposalError, ProposalSpec
from arbiter.models import Event, Principal, StagedChange


class DomainError(ValueError):
    """事件在当前状态下非法。"""


@dataclass(frozen=True, slots=True)
class RepoState:
    version: int = 0
    # (path, sha256)，按 path 排序。内容不在这里——它在事件里。
    files: tuple[tuple[str, str], ...] = ()

    def sha_of(self, path: str) -> str | None:
        for name, digest in self.files:
            if name == path:
                return digest
        return None


GENESIS = RepoState()

# 提案可写的范围。`tests/` **不在其中**：判分用的测试必须冻结，
# 否则「通过测试」这件事没有意义——被测对象可以自己改判分标准。
WRITABLE_PREFIXES = ("src/",)
# 只能由系统引导写入，写进去之后内容不得再变（TDD pack_repo 不变式 ③）
FROZEN_PREFIXES = ("tests/",)
ALLOWED_PREFIXES = WRITABLE_PREFIXES + FROZEN_PREFIXES
MAX_FILE_BYTES = 20_000

EVENT_TYPES = frozenset({"file_written", "memory_written", "snapshot_written"})
CONTENT_EVENT_TYPES = frozenset({"file_written"})

AUTHORITY: dict[str, frozenset[str]] = {
    "dev": frozenset({"write_file", "write_files"}),
    "reflector": frozenset({"record_memory"}),
}


# ---------------------------------------------------------------- 指纹
def tree_sha(files: Iterable[tuple[str, str]]) -> str:
    """文件树的指纹：只由 (path, sha) 决定，与写入顺序无关。"""
    material = "\n".join(f"{path}\0{digest}" for path, digest in sorted(files))
    return f"sha256:v1:{sha256_hex(material.encode('utf-8'))}"


def blob_sha(content: str) -> str:
    return f"sha256:v1:{sha256_hex(content.encode('utf-8'))}"


def patch_sha(files: Iterable[tuple[str, str]], baseline_tree_sha: str) -> str:
    """补丁指纹：**同一基线 + 整组按规范化路径排序的内容哈希**。

    两个性质都是刻意的：
      * 把基线算进去——同一份内容打在不同基线上，是两份不同的补丁；
      * 先排序再算——输入顺序不改变指纹，否则「同一份补丁」会有多个合法身份。
    """
    body = "\n".join(f"{path}\0{blob_sha(content)}" for path, content in sorted(files))
    material = f"{baseline_tree_sha}\n{body}"
    return f"sha256:v1:{sha256_hex(material.encode('utf-8'))}"


def payload_files(payload: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    """把两种载荷形态（单文件 / 多文件）统一成一组 (path, content)。

    多文件用 `{"files": [{"path","content"}, ...]}`；单文件保留 `{"path","content"}`。
    统一之后，指纹、展开、执行器三处只需要认一种形态。
    """
    raw = payload.get("files")
    if raw is None:
        return ((_require_str(payload, "path"), _require_str(payload, "content")),)
    if not isinstance(raw, list) or not raw:
        raise ProposalError("files 必须是非空数组")
    files: list[tuple[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, Mapping):
            raise ProposalError("files 的每一项必须是对象")
        path = _require_str(item, "path")
        content = _require_str(item, "content")
        if path in seen:
            raise ProposalError(f"同一补丁里重复的路径：{path!r}")
        seen.add(path)
        files.append((path, content))
    return tuple(files)


def to_dict(state: RepoState) -> dict[str, Any]:
    return {
        "version": state.version,
        "files": [[path, digest] for path, digest in state.files],
    }


def from_dict(raw: Mapping[str, Any]) -> RepoState:
    return RepoState(
        version=int(raw["version"]),
        files=tuple((str(path), str(digest)) for path, digest in raw["files"]),
    )


def state_hash(state: RepoState) -> str:
    return _state_hash(to_dict(state))


def expected_tree_sha(state: RepoState) -> str:
    return tree_sha(state.files)


# ---------------------------------------------------------------- 状态转移
def apply(state: RepoState, event: Event) -> RepoState:
    if event.type in ("memory_written", "snapshot_written"):
        # 与 ledger 同一个约定：记忆与快照事实不改变业务状态
        return state

    if event.type == "file_written":
        path = _require_str(event.payload, "path")
        content = _require_str(event.payload, "content")
        digest = blob_sha(content)
        kept = tuple((p, h) for p, h in state.files if p != path)
        files = tuple(sorted(kept + ((path, digest),)))
        return RepoState(version=event.seq, files=files)

    raise DomainError(f"未知事件类型：{event.type!r}")


# ---------------------------------------------------------------- 不变式
def invariants(state: RepoState) -> list[str]:
    problems: list[str] = []
    for path, digest in state.files:
        if not path.startswith(ALLOWED_PREFIXES):
            problems.append(f"路径不在允许范围内：{path!r}")
        if ".." in path or path.startswith("/"):
            problems.append(f"路径含越界片段：{path!r}")
        if not digest.startswith("sha256:"):
            problems.append(f"非法内容指纹：{digest!r}")
    return problems


# ---------------------------------------------------------------- 提案
def _derive_binds(payload: Mapping[str, Any], state: RepoState) -> Mapping[str, Any]:
    """期望绑定值：由（基线状态, 载荷）推导，而不是从载荷抄。

    **没有这个函数，「回执绑定的是另一份补丁」根本查不出来**——
    因为期望值不存在，比无可比。
    """
    base = expected_tree_sha(state)
    return {
        "baseline_tree_sha": base,
        "patch_sha256": patch_sha(payload_files(payload), base),
    }


PROPOSAL_SPECS: dict[str, ProposalSpec] = {
    "write_files": ProposalSpec(
        "write_files",
        ("file_written",),
        receipt_kind="test_run",
        receipt_binds=("baseline_tree_sha", "patch_sha256"),
        derive_binds=_derive_binds,
    ),
    "write_file": ProposalSpec(
        "write_file",
        ("file_written",),
        receipt_kind="test_run",
        receipt_binds=("baseline_tree_sha", "patch_sha256"),
        derive_binds=_derive_binds,
    ),
    "record_memory": ProposalSpec(
        "record_memory",
        ("memory_written",),
        audience_field="audience",
        mirrors_evidence=True,
    ),
}


def expand(
    proposal_type: str, payload: Mapping[str, Any], base_seq: int
) -> tuple[StagedChange, ...]:
    if proposal_type in ("write_file", "write_files"):
        files = payload_files(payload)
        changes: list[StagedChange] = []
        for offset, (path, content) in enumerate(sorted(files)):
            if path.startswith(FROZEN_PREFIXES):
                raise ProposalError(
                    f"{path!r} 是判分用的测试，已冻结：提案不得修改测试用例"
                )
            if not path.startswith(WRITABLE_PREFIXES):
                raise ProposalError(f"路径不在可写范围内：{path!r}")
            if ".." in path or path.startswith("/"):
                raise ProposalError(f"路径含越界片段：{path!r}")
            if len(content.encode("utf-8")) > MAX_FILE_BYTES:
                raise ProposalError(f"{path!r} 超过 {MAX_FILE_BYTES} 字节")
            changes.append(
                StagedChange(
                    seq=base_seq + 1 + offset,
                    type="file_written",
                    payload={"path": path, "content": content},
                )
            )
        return tuple(changes)

    if proposal_type == "record_memory":
        return (
            StagedChange(
                seq=base_seq + 1,
                type="memory_written",
                payload={
                    "memory_id": f"mem_{base_seq + 1:08d}",
                    "subject": _require_str(payload, "subject"),
                    "audience": _require_str(payload, "audience"),
                    "summary": _require_str(payload, "summary"),
                    "replaces": list(payload.get("replaces", [])),
                    "evidence": [],
                },
            ),
        )

    raise ProposalError(f"没有为 {proposal_type!r} 定义展开规则")


def visible(event: Event, principal: Principal) -> bool:
    if principal.id == "reflector":
        return True
    return event.actor == principal.id or event.actor == "system"


_RENDER = {
    "file_written": lambda payload: f"写入 {payload.get('path')}",
    "memory_written": lambda payload: f"记忆 {payload.get('memory_id')}",
    "snapshot_written": lambda payload: "快照锚点",
}


def render_event(event: Event) -> str:
    body = _RENDER.get(event.type, lambda payload: event.type)(event.payload)
    return f"[{event.event_id}] {body}"


def render_task(task: Any) -> str:
    goal = task.params.get("goal") if hasattr(task, "params") else None
    return f"任务：{goal or '让仓库里的测试全部通过'}"


def authority_text(principal: Principal) -> str:
    allowed = sorted(AUTHORITY.get(principal.id, frozenset()))
    return f"主体 {principal.id}；允许的提案类型：" + ("、".join(allowed) or "无")


def state_text(state: RepoState) -> str:
    return f"{len(state.files)} 个文件；树 {expected_tree_sha(state)[-16:]}"


def required_evidence(task: Any, view: Any) -> Any:
    """W6 首片暂不需要历史证据：任务参数自带路径与内容。"""
    from arbiter.evidence import EvidenceResolved

    return EvidenceResolved(frozenset(), "仓库任务不需要引用历史事件")


# ---------------------------------------------------------------- 物化
def latest_contents(store: Any, upto_seq: int) -> dict[str, str]:
    """从事实层扫出每个路径的最新内容。

    这就是「重建工作区」的全部秘密：**扫日志**。不读 Git，也不读任何缓存。
    """
    contents: dict[str, str] = {}
    for event in store.iter_events(upto_seq=upto_seq):
        if event.type != "file_written":
            continue
        contents[str(event.payload["path"])] = str(event.payload["content"])
    return contents


def materialize(store: Any, dest: Any, upto_seq: int) -> str:
    """把 `upto_seq` 处的文件树写到 `dest`，返回**实际写出来的树的指纹**。

    返回值是从落盘结果反算的，不是从状态抄的——两者相等才算「导出正确」。
    """
    from pathlib import Path

    root = Path(dest)
    root.mkdir(parents=True, exist_ok=True)
    # 只清业务文件：`.git` 与 `.arbiter` 是投影自己的东西，不属于文件树
    for child in sorted(root.rglob("*"), reverse=True):
        relative = child.relative_to(root).as_posix()
        if relative.startswith(".git") or relative.startswith(".arbiter"):
            continue
        if child.is_file():
            child.unlink()
        elif child.is_dir():
            try:
                child.rmdir()
            except OSError:
                pass

    written: list[tuple[str, str]] = []
    for path, content in sorted(latest_contents(store, upto_seq).items()):
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")
        written.append((path, blob_sha(content)))
    return tree_sha(written)


IGNORED_DIRS = frozenset({".git", ".arbiter", "__pycache__"})
IGNORED_SUFFIXES = (".pyc", ".pyo")


def is_artifact(relative: str) -> bool:
    """运行产物不算文件树的一部分。

    测试在 worktree 里跑，会生成 `__pycache__`——如果它进树哈希，
    那么「跑过测试」和「没跑过测试」的文件树就永远对不上。
    """
    parts = relative.split("/")
    if any(part in IGNORED_DIRS for part in parts):
        return True
    return relative.endswith(IGNORED_SUFFIXES)


def tree_sha_of_dir(directory: Any) -> str:
    """从磁盘反算树指纹（跳过 `.git`、元数据目录与运行产物）。"""
    from pathlib import Path

    root = Path(directory)
    written: list[tuple[str, str]] = []
    for file_path in sorted(root.rglob("*")):
        if not file_path.is_file():
            continue
        relative = file_path.relative_to(root).as_posix()
        if is_artifact(relative):
            continue
        written.append((relative, blob_sha(file_path.read_text(encoding="utf-8"))))
    return tree_sha(written)


def clean_artifacts(directory: Any) -> None:
    """删掉运行产物，免得它们被 Git 一起提交。"""
    from pathlib import Path
    import shutil as _shutil

    root = Path(directory)
    for cache in list(root.rglob("__pycache__")):
        _shutil.rmtree(cache, ignore_errors=True)


def _require_str(payload: Mapping[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value:
        raise DomainError(f"字段 {key!r} 必须是非空 str")
    return value
