"""仓库域的只读工具。

两条规矩：

1. **从固定版本的事实层读。** 版本是任务开始时钉住的 `upto_seq`，
   工具不会读「当前」状态——否则同一轮里前后两次读取可能读到不同的世界。
2. **沿用主体可见性。** 读得到什么，取决于 `visible()`；工具不是特权通道。

内容来自事件（`file_written`），不是文件系统。所以「读文件」这件事和
「从日志重建工作区」走的是同一条路径——H1 已经证明它能脱离 Git 工作区工作。
"""

from __future__ import annotations

from typing import Any

from arbiter.models import Principal
from arbiter.tools import ToolCall, ToolOutcome

from . import repo


class RepoTools:
    """只读：list_files / read_file。"""

    def __init__(self, store: Any, principal: Principal, upto_seq: int) -> None:
        self.store = store
        self.principal = principal
        self.upto_seq = upto_seq

    def execute(self, call: ToolCall) -> ToolOutcome:
        if call.tool == "list_files":
            return self._list_files(call)
        if call.tool == "read_file":
            return self._read_file(call)
        return ToolOutcome(call=call, status="unsupported", detail=f"未知工具：{call.tool}")

    # ------------------------------------------------------------------ 工具
    def _visible_events(self) -> list[Any]:
        return [
            event
            for event in self.store.iter_events(upto_seq=self.upto_seq)
            if event.type == "file_written" and repo.visible(event, self.principal)
        ]

    def _list_files(self, call: ToolCall) -> ToolOutcome:
        paths = sorted({str(event.payload["path"]) for event in self._visible_events()})
        content = "\n".join(paths)
        return ToolOutcome(
            call=call,
            status="ok",
            version=self.upto_seq,
            content=content,
            content_sha=repo.blob_sha(content),
            detail=f"{len(paths)} 个文件",
        )

    def _read_file(self, call: ToolCall) -> ToolOutcome:
        path = call.path
        if not path:
            return ToolOutcome(call=call, status="missing", detail="缺少 path")

        # 最新一次写入该路径的事件（在固定版本之前、且对当前主体可见）
        events = [
            event for event in self._visible_events() if str(event.payload["path"]) == path
        ]
        if not events:
            return ToolOutcome(
                call=call, status="missing", version=self.upto_seq, detail=f"读不到 {path}"
            )

        latest = max(events, key=lambda event: event.seq)
        content = str(latest.payload["content"])
        return ToolOutcome(
            call=call,
            status="ok",
            version=int(latest.seq),
            content=content,
            content_sha=repo.blob_sha(content),
            # 这条内容背后的事件 id：下一轮装配把它们作为**可引用证据**
            event_ids=(latest.event_id,),
            detail=f"{len(content)} 字符",
        )


TOOL_MANIFEST = ("list_files", "read_file")
