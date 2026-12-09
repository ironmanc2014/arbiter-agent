"""在运营账本的 SQLite 连接上保存会话记录和服务用量。"""

from __future__ import annotations

import json
import sqlite3
from math import isfinite
from typing import Any


_SCHEMA = """
CREATE TABLE IF NOT EXISTS ops_chat_attempts (
    attempt_id INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL,
    principal TEXT NOT NULL,
    result_json TEXT NOT NULL,
    latency_ms REAL NOT NULL,
    model_calls INTEGER NOT NULL,
    calls_with_usage INTEGER NOT NULL,
    input_tokens INTEGER,
    output_tokens INTEGER,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE INDEX IF NOT EXISTS ops_chat_attempts_session
    ON ops_chat_attempts (session_id, attempt_id);
"""


class OpsTraceStore:
    """在账本写入者线程上追加每次已处理的聊天请求。"""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._conn = connection
        self._conn.executescript(_SCHEMA)

    def get(self, session_id: str) -> dict[str, Any] | None:
        rows = self._conn.execute(
            """SELECT principal, result_json, latency_ms, model_calls,
                      calls_with_usage, input_tokens, output_tokens, created_at
               FROM ops_chat_attempts WHERE session_id = ? ORDER BY attempt_id""",
            (session_id,),
        ).fetchall()
        if not rows:
            return None
        attempts = []
        for row in rows:
            principal, result_json, latency_ms, calls, reported, inputs, outputs, created_at = row
            attempts.append({
                "result": json.loads(result_json),
                "latency_ms": latency_ms,
                "model_calls": calls,
                "usage": None if inputs is None and outputs is None and not reported else {
                    "calls_with_usage": reported,
                    "input_tokens": inputs,
                    "output_tokens": outputs,
                },
                "created_at": created_at,
            })
        return {"session_id": session_id, "principal": principal, **attempts[-1], "attempts": attempts}

    def record(
        self,
        session_id: str,
        principal: str,
        result: dict[str, Any],
        *,
        latency_ms: float,
        model_calls: int,
        usage: dict[str, int | None] | None,
    ) -> dict[str, Any]:
        if not isfinite(latency_ms) or latency_ms < 0 or model_calls < 0:
            raise ValueError("服务耗时和模型调用数必须为非负有限值")
        if model_calls == 0:
            calls_with_usage = input_tokens = output_tokens = 0
        else:
            reported = usage or {}
            calls_with_usage = reported.get("calls_with_usage", 0) or 0
            if not 0 <= calls_with_usage <= model_calls:
                raise ValueError("带用量的调用数超出模型调用数")
            input_tokens = reported.get("input_tokens") if calls_with_usage else None
            output_tokens = reported.get("output_tokens") if calls_with_usage else None

        cursor = self._conn.execute(
            """INSERT INTO ops_chat_attempts (
                   session_id, principal, result_json, latency_ms, model_calls,
                   calls_with_usage, input_tokens, output_tokens
               ) SELECT ?, ?, ?, ?, ?, ?, ?, ?
               WHERE NOT EXISTS (
                   SELECT 1 FROM ops_chat_attempts WHERE session_id = ? AND principal <> ?
               )""",
            (session_id, principal, json.dumps(result, ensure_ascii=False, allow_nan=False),
             latency_ms, model_calls, calls_with_usage, input_tokens, output_tokens,
             session_id, principal),
        )
        if cursor.rowcount == 0:
            raise PermissionError("会话属于其他账号")
        trace = self.get(session_id)
        assert trace is not None
        return trace

    def metrics(self) -> dict[str, int | float | None]:
        """按聊天请求计算最近秩 P95，汇总已报告用量并标记缺口。"""
        sessions, requests, model_calls, reported, inputs, outputs, missing = self._conn.execute(
            """SELECT COUNT(DISTINCT session_id), COUNT(*), COALESCE(SUM(model_calls), 0),
                      COALESCE(SUM(calls_with_usage), 0),
                      SUM(input_tokens) FILTER (WHERE model_calls > 0),
                      SUM(output_tokens) FILTER (WHERE model_calls > 0),
                      COUNT(*) FILTER (
                          WHERE calls_with_usage < model_calls OR input_tokens IS NULL
                                OR output_tokens IS NULL
                      )
               FROM ops_chat_attempts"""
        ).fetchone()
        p95_latency_ms = None
        if requests:
            rank = (95 * requests + 99) // 100
            p95_latency_ms = self._conn.execute(
                "SELECT latency_ms FROM ops_chat_attempts ORDER BY latency_ms LIMIT 1 OFFSET ?",
                (rank - 1,),
            ).fetchone()[0]
            if model_calls == 0:
                inputs = outputs = 0
        return {
            "sessions": sessions,
            "requests": requests,
            "p95_latency_ms": p95_latency_ms,
            "model_calls": model_calls,
            "calls_with_usage": reported,
            "input_tokens": inputs,
            "output_tokens": outputs,
            "requests_missing_usage": missing,
        }
