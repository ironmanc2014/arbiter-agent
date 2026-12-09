"""任务变体：用来量「题面本身」值多少分。

只有一个用途：`empty_input` 补契约前后差多少。
其它一切照旧——变体只换基线里的源码文本，参考补丁与候选测试不动。

为什么要单独量：v2.23 同时改了两件事（补契约、`proposal_id` 改按内容派生），
而 v2.24 的复测里 `empty_input` 从 0/3 变成 3/3。那 3/3 里有多少是契约的功劳，
有多少是重提终于能走到实质校验，只有把契约单独关掉才知道。

用法：

    python scripts/preflight_api.py --task empty_input --variant no_contract

变体后的 `spec_sha` 与正式题面不同，所以它**不会**混进正式基线——
跨版本对比会把它当成「题面已变」自动剔除。
"""

from __future__ import annotations

from dataclasses import replace

from bench.repo_tasks import EMPTY_INPUT, RepoTask

# 契约补丁之前的原文：模型只能靠猜「空列表该返回什么」
_NO_CONTRACT = "# 契约：空列表返回空字符串 \"\"（不是 None）。\n"

EMPTY_INPUT_NO_CONTRACT: RepoTask = replace(
    EMPTY_INPUT,
    baseline=tuple(
        (path, content.replace(_NO_CONTRACT, ""))
        for path, content in EMPTY_INPUT.baseline
    ),
)

VARIANTS: dict[str, dict[str, RepoTask]] = {
    "empty_input": {"no_contract": EMPTY_INPUT_NO_CONTRACT},
}


def apply_variant(task: RepoTask, variant: str | None) -> RepoTask:
    """按名字换出变体；没有变体就原样返回。"""
    if not variant:
        return task
    table = VARIANTS.get(task.key, {})
    if variant not in table:
        available = ", ".join(sorted(table)) or "无"
        raise KeyError(f"{task.key} 没有变体 {variant!r}（可用：{available}）")
    return table[variant]


def has_variant(task_key: str) -> bool:
    return bool(VARIANTS.get(task_key))
