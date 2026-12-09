"""在临时 Compose 项目或本机 HTTP 进程中验证运营服务和 SQLite 恢复。"""

import argparse
import json
import os
import socket
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import monotonic, perf_counter, sleep
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]
OPERATOR = "demo-operator"
LEAD = "demo-lead"


@contextmanager
def compose_service(port: int):
    project = f"arbiter-ops-check-{uuid4().hex[:12]}"
    environment = {**os.environ, "OPS_PORT": str(port)}

    def compose(*args: str, check: bool = True) -> None:
        subprocess.run(
            ["docker", "compose", "--project-name", project, *args],
            cwd=ROOT, env=environment, check=check,
        )

    def restart() -> None:
        compose("up", "--force-recreate", "--no-build", "--wait", "--wait-timeout", "40")

    try:
        compose("up", "--build", "--wait", "--wait-timeout", "40")
        yield restart
    finally:
        compose("down", "--volumes", "--rmi", "local", check=False)


@contextmanager
def local_service(port: int):
    with TemporaryDirectory(prefix="arbiter-ops-check-") as directory:
        environment = {**os.environ, "OPS_DB_PATH": str(Path(directory) / "ops.sqlite3")}
        process = None

        def stop() -> None:
            if process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)

        def restart() -> None:
            nonlocal process
            stop()
            with socket.socket() as port_probe:
                port_probe.bind(("127.0.0.1", port))
            process = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "ops.service:app", "--host", "127.0.0.1",
                 "--port", str(port), "--workers", "1", "--log-level", "warning"],
                cwd=ROOT, env=environment,
            )
            deadline = monotonic() + 10
            while monotonic() < deadline:
                if process.poll() is not None:
                    raise RuntimeError(f"Uvicorn 启动失败，退出码 {process.returncode}")
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                        return
                except OSError:
                    sleep(0.05)
            raise TimeoutError("等待本机 Uvicorn 启动超时")

        try:
            restart()
            yield restart
        finally:
            stop()


def verify(port: int, sessions: int, *, local: bool = False) -> dict:
    client = build_opener(ProxyHandler({}))

    def request(path: str, token: str, body: dict | None = None, *, stream: bool = False):
        headers = {"Authorization": f"Bearer {token}"}
        if stream:
            headers["Accept"] = "text/event-stream"
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        with client.open(Request(f"http://127.0.0.1:{port}{path}", data, headers), timeout=10) as response:
            if not stream:
                return json.load(response)
            assert response.headers.get_content_type() == "text/event-stream"
            blocks = response.read().decode().strip().split("\n\n")
        names = [block.splitlines()[0].removeprefix("event: ") for block in blocks]
        assert names == ["status", "tool", "tool", "result"], names
        return json.loads(blocks[-1].splitlines()[1].removeprefix("data: "))

    def draft(session_id: str, *, stream: bool = False) -> dict:
        result = request("/chat", OPERATOR, {
            "session_id": session_id,
            "instruction": "给 player_001 补发 1 金币，原因：活动结算遗漏",
        }, stream=stream)
        assert result["status"] == "draft_ready", result
        assert result["actions"] == ["query_player", "search_runbook", "create_draft"], result
        return result

    def propose(session_id: str, result: dict) -> tuple[dict, dict]:
        body = {"draft_id": result["draft_id"], "idempotency_key": f"grant-{session_id}"}
        pending = request("/propose", OPERATOR, body)
        assert pending["status"] == "pending" and pending["event_ids"] == [], pending
        return body, pending

    def approve(pending: dict) -> dict:
        result = request("/approve", LEAD, {"ticket_id": pending["ticket_id"], "decision": "approve"})
        assert result["status"] == "accepted" and len(result["event_ids"]) == 1, result
        return result

    def revert(result: dict, session_id: str) -> dict:
        reversal = request("/revert", LEAD, {
            "compensation_id": result["operation_id"], "reason": "摘要复核",
            "idempotency_key": f"revert-{session_id}",
        })
        assert reversal["status"] == "accepted" and len(reversal["event_ids"]) == 1, reversal
        return reversal

    service = local_service if local else compose_service
    with service(port) as restart:
        session_id = "restart-smoke"
        chat = draft(session_id, stream=True)
        body, pending = propose(session_id, chat)
        assert request("/events", LEAD)["events"] == []

        restart()
        trace = request(f"/trace/{session_id}", OPERATOR)
        assert trace["result"] == chat
        chat_elapsed = [trace["latency_ms"]]
        assert request("/propose", OPERATOR, body) == pending
        accepted = approve(pending)
        before_restart = request("/events", LEAD)["events"]
        assert [event["event_id"] for event in before_restart] == accepted["event_ids"]

        restart()
        assert request("/events", LEAD)["events"] == before_restart
        reversal = revert(accepted, session_id)
        events = request("/events", LEAD)["events"]
        assert [event["type"] for event in events] == ["compensated", "reverted"]
        assert events[0] == before_restart[0] and events[1]["event_id"] == reversal["event_ids"][0]

        elapsed = []
        measured_sessions = [f"latency-{index + 1}" for index in range(sessions)]
        for session_id in measured_sessions:
            started = perf_counter()
            _, pending = propose(session_id, draft(session_id))
            revert(approve(pending), session_id)
            elapsed.append((perf_counter() - started) * 1000)

        chat_elapsed.extend(
            request(f"/trace/{session_id}", OPERATOR)["latency_ms"]
            for session_id in measured_sessions
        )

        assert len(request("/events", LEAD)["events"]) == 2 * (sessions + 1)
        metrics = request("/metrics", LEAD)
        assert metrics["sessions"] == sessions + 1 == metrics["requests"]
        assert metrics["model_calls"] == metrics["input_tokens"] == metrics["output_tokens"] == 0
        return {
            "runtime": "local_uvicorn" if local else "compose",
            "restart_smoke": "passed",
            "measured_full_sessions": sessions,
            "full_session_client_median_ms": round(median(elapsed), 3),
            "full_session_client_max_ms": round(max(elapsed), 3),
            "measured_chat_requests_including_smoke": len(chat_elapsed),
            "chat_service_median_ms": round(median(chat_elapsed), 3),
            "chat_service_max_ms": round(max(chat_elapsed), 3),
            "external_tokens_per_session": 0,
        }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=18084)
    parser.add_argument("--sessions", type=int, default=20)
    parser.add_argument("--local", action="store_true", help="在本机启动 Uvicorn 和临时 SQLite")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535 or not 1 <= args.sessions <= 100:
        parser.error("port 必须在 1–65535，sessions 必须在 1–100")
    print(json.dumps(verify(args.port, args.sessions, local=args.local), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
