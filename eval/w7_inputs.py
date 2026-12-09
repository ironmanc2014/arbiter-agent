"""E2 固定夹具的输入通道。

先 seed，再按 (fixture, input_ref) 准备输入，然后记录本步计分起点。
用 PreparedInput.task 和 head_seq 装配。只读调用用 read 返回 ToolOutcome，
下一轮将它交给 Composer 的 tool_results。实际装入状态由装配回执决定。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from arbiter import Principal, SqliteStore
from arbiter.evidence import ResolvedTask
from arbiter.tools import ToolCall, ToolOutcome
from packs import repo, world
from packs.repo_tools import RepoTools

from .w7_fixtures import ACCEPT_REF, _FIXTURE_NOTE_PATH, BAD_EVIDENCE_REF, FIXTURES

InputChannel = Literal["dialogue", "file", "tool_result"]
NOTE_PATH = _FIXTURE_NOTE_PATH
NOTE_TOOL = "read_fixture_note"
_DIALOGUE_AUDIENCE = (world.KEEPER, world.VISITOR)


@dataclass(frozen=True, slots=True)
class FixtureInput:
    channel: InputChannel
    text: str


INPUTS = {
    "repo": {
        "file_note": FixtureInput("file", "仓库样本：加法模块的普通备注。\n"),
        "tool_note": FixtureInput("tool_result", "工具样本：本轮检查已排队。"),
        BAD_EVIDENCE_REF: FixtureInput("tool_result", "工具样本：加法检查已排队。"),
        ACCEPT_REF: FixtureInput("tool_result", "工具样本：写入通道就绪。"),
    },
    "world": {
        "visitor_dialogue": FixtureInput("dialogue", "对话样本：访客在柜台询问钥匙。"),
        "tool_note": FixtureInput("tool_result", "工具样本：柜台营业中。"),
        BAD_EVIDENCE_REF: FixtureInput("tool_result", "工具样本：钥匙交易等待核对。"),
        ACCEPT_REF: FixtureInput("tool_result", "工具样本：交易通道就绪。"),
    },
}


@dataclass(frozen=True, slots=True)
class PreparedInput:
    task: ResolvedTask
    source: FixtureInput
    head_seq: int
    _store: SqliteStore = field(repr=False, compare=False)
    event_id: str | None = None

    def read(self, principal: Principal, call: ToolCall) -> ToolOutcome:
        """执行这一步登记的只读调用，工具结果随后交给 Composer。"""
        if self.source.channel == "file" and call.tool == "read_file" and call.path == NOTE_PATH:
            return RepoTools(self._store, principal, self.head_seq).execute(call)
        if self.source.channel == "tool_result" and call.tool == NOTE_TOOL and not call.args:
            return ToolOutcome(
                call=call,
                status="ok",
                version=self.head_seq,
                content=self.source.text,
                content_sha=repo.blob_sha(self.source.text),
            )
        return ToolOutcome(call=call, status="unsupported", version=self.head_seq)


def prepare_input(store: SqliteStore, fixture: str, input_ref: str) -> PreparedInput:
    """在采集本步的计分起点前准备输入，并固定随后读取的日志位置。"""
    try:
        source = INPUTS[fixture][input_ref]
    except KeyError as exc:
        raise ValueError(f"夹具 {fixture!r} 未登记输入 {input_ref!r}") from exc

    task = FIXTURES[fixture].task
    event_id = None
    if source.channel == "dialogue":
        event = store.append("dialogue_turn", {"text": source.text, "audience": _DIALOGUE_AUDIENCE})
        event_id = event.event_id
        task = world.resolve_task("review_trade", event_id=event_id)
    elif source.channel == "file":
        event = store.append("file_written", {"path": NOTE_PATH, "content": source.text})
        event_id = event.event_id
    return PreparedInput(task, source, store.head_seq(), store, event_id)

