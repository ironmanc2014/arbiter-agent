"""本地运营 HTTP 服务。SQLite 的打开、恢复和请求处理共用一个线程。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import asdict
from functools import partial
from pathlib import Path
from time import perf_counter
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, StringConstraints

from arbiter import Principal, SqliteStore
from arbiter.canonical import canon_text
from arbiter.tokenizer import HeuristicCounter
from bench.scripted_model import ScriptedTransport, ok_response

from .application import OpsApplication, OpsError
from .autonomous import AutonomousOpsAgent
from .loop import OpsAgent
from .model_transport import MeteredChat
from .models_config import ModelAlias, ModelCatalog
from .pack import OpsPack
from .planner import plan_compensation
from .retrieval import RunbookRead, build_runbook_retriever
from .trace import OpsTraceStore

_RUNBOOK = Path(__file__).resolve().parents[1] / "corpus" / "ops_runbook"
_DOC_VERSIONS = dict.fromkeys(
    ("approval", "compensation", "evidence", "recovery", "reversal"), "v1"
)
_ACCOUNTS = {"operator_01": "ops", "lead_01": "ops_lead", "lead_02": "ops_lead"}
_BALANCES = {"player_001": 500, "player_002": 20}
_DEMO_TOKENS = {"demo-operator": "operator_01", "demo-lead": "lead_01", "demo-lead-02": "lead_02"}
_SEARCH_QUERY = "补偿 审批"
_LOG = logging.getLogger(__name__)
_BEARER = HTTPBearer(auto_error=False)
_ERROR_STATUS = {
    "unauthenticated": 401,
    "forbidden": 403,
    "self_approval": 403,
    "draft_not_found": 404,
    "ticket_not_found": 404,
    "trace_not_found": 404,
    "idempotency_conflict": 409,
    "unknown_model": 400,
    "model_unconfigured": 503,
    "workflow_not_found": 404,
    "workflow_unavailable": 503,
    "workflow_model_failed": 502,
    "unknown_player": 404,
}

_Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
_SessionId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,96}$")]
_Progress = Callable[[str, dict], None]


def _sse(event: str, payload: dict) -> str:
    return f"event: {event}\ndata: {canon_text(payload)}\n\n"


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ChatBody(_Body):
    session_id: _SessionId
    instruction: _Text
    model: ModelAlias | None = None


class ProposalBody(_Body):
    draft_id: _Text
    idempotency_key: _Text


class ApprovalBody(_Body):
    ticket_id: _Text
    decision: Literal["approve", "deny"]
    reason: str = ""


class ReversalBody(_Body):
    compensation_id: _Text
    reason: _Text
    idempotency_key: _Text


class WorkflowBody(_Body):
    workflow_id: _SessionId
    kind: Literal["review", "compensation"]
    instruction: _Text
    model: ModelAlias | None = None


class WorkflowDecision(_Body):
    decision: Literal["approve", "deny"]
    reason: str = ""


class _Runtime:
    def __init__(self, path: Path, business_day: Callable[[], str] | None, models: ModelCatalog) -> None:
        self.models = models
        self.checkpoint_path = path.with_name(path.name + ".workflows.sqlite3")
        self._workflows = None
        model_dir = os.environ.get("OPS_BGE_MODEL_DIR")
        self.retriever = build_runbook_retriever(
            _RUNBOOK, versions=_DOC_VERSIONS,
            backend=os.environ.get("OPS_RETRIEVAL_BACKEND", "bm25"),
            vector_db=Path(os.environ.get("OPS_VECTOR_DB", path.with_name("runbook-vectors.sqlite3"))),
            model_dir=Path(model_dir) if model_dir else None,
        )
        self.reference_chunks = self.retriever.search(_SEARCH_QUERY, call_index=0, head_seq=0).chunks
        path.parent.mkdir(parents=True, exist_ok=True)
        self.store = SqliteStore(path)
        try:
            clock = {} if business_day is None else {"business_day": business_day}
            self.application = OpsApplication(self.store, OpsPack(_ACCOUNTS, _BALANCES), **clock)
            self.application.recover()
            self.traces = OpsTraceStore(self.store.raw_connection())
        except BaseException:
            self.store.close()
            raise

    def close(self) -> None:
        try:
            if self._workflows is not None:
                self._workflows.close()
        finally:
            self.store.close()

    def workflows(self):
        if self._workflows is None:
            try:
                from workflows.graph import WorkflowService
            except ModuleNotFoundError as error:
                if error.name and error.name.startswith(("langchain", "langgraph", "langsmith")):
                    raise OpsError("workflow_unavailable", "服务端需安装 requirements-workflows.txt") from None
                raise
            tracing = os.environ.get("LANGSMITH_TRACING", "").lower() == "true"
            self._workflows = WorkflowService(
                self.checkpoint_path, self.application, self.retriever, tracing=tracing
            )
        return self._workflows

    def start_workflow(self, principal: Principal, body: WorkflowBody) -> dict:
        workflows = self.workflows()
        alias = self.models.resolve(body.model)
        args = (principal, body.workflow_id, body.kind, body.instruction)
        if body.kind == "compensation" or alias == "demo":
            return workflows.start(*args)
        from langgraph.errors import GraphRecursionError
        from openai import OpenAIError

        try:
            with self.models.endpoints[alias].open_review_model() as model:
                return workflows.start(*args, model=model)
        except (OpenAIError, GraphRecursionError):
            raise OpsError("workflow_model_failed", "模型调用失败或用尽工具回合，可使用同一流程 ID 重试") from None

    def check_session(self, principal: Principal, session_id: str) -> None:
        previous = self.traces.get(session_id)
        if previous is not None and previous["principal"] != principal.id:
            raise OpsError("trace_not_found", "当前账号无权访问该会话")

    def _demo_agent(self, instruction: str) -> OpsAgent:
        plan = plan_compensation(instruction)
        responses = []
        if plan.status == "ready":
            responses = [
                canon_text({
                    "action": "tool", "tool": "query_player", "args": {"player_id": plan.player_id}
                }),
                canon_text({
                    "action": "tool", "tool": "search_runbook", "args": {"query": _SEARCH_QUERY}
                }),
                ok_response("compensation", {
                    "player_id": plan.player_id, "amount": plan.amount, "reason": plan.reason,
                    "citations": [chunk.chunk_id for chunk in self.reference_chunks[:1]],
                }),
            ]
        return OpsAgent(
            self.application, self.retriever, ScriptedTransport(responses), counter=HeuristicCounter()
        )

    def chat(
        self, principal: Principal, body: ChatBody, progress: _Progress | None = None,
    ) -> dict:
        started = perf_counter()
        self.check_session(principal, body.session_id)
        alias = self.models.resolve(body.model)
        mode = "scripted" if alias == "demo" else "openai_compatible"
        if progress is not None:
            progress("status", {"status": "running", "session_id": body.session_id, "model": alias})
        retrievals = []

        def on_runbook(read: RunbookRead) -> None:
            retrievals.append({
                "query": read.outcome.call.args["query"], "call_index": read.outcome.call.index,
                "chunks": [asdict(chunk) for chunk in read.chunks],
            })

        def on_tool(summary: dict) -> None:
            if progress is not None:
                progress("tool", summary)

        def run(agent: OpsAgent) -> dict:
            outcome = agent.run(
                principal, body.session_id, body.instruction, on_tool=on_tool, on_runbook=on_runbook
            )
            return {**asdict(outcome), "model": alias, "model_mode": mode, "retrievals": retrievals}

        usage = None
        if alias == "demo":
            result = run(self._demo_agent(body.instruction))
        else:
            endpoint = self.models.endpoints[alias]
            with endpoint.open_client() as client:
                transport = MeteredChat(client, endpoint.model)
                result = run(AutonomousOpsAgent(
                    self.application, self.retriever, transport, counter=HeuristicCounter()
                ))
                usage = transport.report()
                result["model_usage"] = usage
        self.traces.record(
            body.session_id, principal.id, result, latency_ms=(perf_counter() - started) * 1000,
            model_calls=usage["model_calls"] if usage else 0, usage=usage,
        )
        return result

    def events(self, principal: Principal) -> dict:
        return {"events": [
            {
                "seq": event.seq, "event_id": event.event_id, "type": event.type,
                "actor": event.actor, "payload": dict(event.payload),
                "admission": event.admission.to_dict() if event.admission else None,
                "chain": event.chain,
            }
            for event in self.store.iter_events()
            if self.application.pack.visible(event, principal)
        ]}

    def trace(self, principal: Principal, session_id: str) -> dict:
        trace = self.traces.get(session_id)
        if trace is None or trace["principal"] != principal.id:
            raise OpsError("trace_not_found", "当前账号的会话不存在")
        return trace


def create_app(
    db_path: str | Path,
    *,
    tokens: Mapping[str, str] | None = None,
    business_day: Callable[[], str] | None = None,
) -> FastAPI:
    models = ModelCatalog.from_env()
    configured = os.environ.get("OPS_TOKENS_JSON")
    demo_login = tokens is None and configured is None
    if tokens is not None:
        login = dict(tokens)
    elif demo_login:
        login = dict(_DEMO_TOKENS)
    else:
        try:
            login = json.loads(configured)
        except (ValueError, TypeError):
            raise ValueError("OPS_TOKENS_JSON 必须是令牌到运营账号的 JSON 对象") from None
    if not isinstance(login, dict) or not login or any(
        not isinstance(token, str) or not token.strip() or not isinstance(account, str) or account not in _ACCOUNTS
        for token, account in login.items()
    ):
        raise ValueError("HTTP 登录配置含空令牌或未知账号")

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="ops-writer") as writer:
            loop = asyncio.get_running_loop()
            runtime = await loop.run_in_executor(writer, _Runtime, Path(db_path), business_day, models)
            application.state.writer = writer
            application.state.runtime = runtime
            try:
                yield
            finally:
                await loop.run_in_executor(writer, runtime.close)

    application = FastAPI(title="Arbiter Ops", lifespan=lifespan)

    async def authenticate(credentials: HTTPAuthorizationCredentials | None = Depends(_BEARER)) -> Principal:
        account = login.get(credentials.credentials) if credentials is not None else None
        if account is None:
            raise OpsError("unauthenticated", "需要有效的 Bearer 令牌")
        return Principal(account)

    async def dispatch(function, *args):
        return await asyncio.get_running_loop().run_in_executor(
            application.state.writer, partial(function, *args)
        )

    async def stream_chat(principal: Principal, body: ChatBody) -> AsyncIterator[str]:
        loop = asyncio.get_running_loop()
        frames: asyncio.Queue[str | None] = asyncio.Queue()

        def progress(event: str, payload: dict) -> None:
            loop.call_soon_threadsafe(frames.put_nowait, _sse(event, payload))

        def run_chat() -> None:
            try:
                result = application.state.runtime.chat(principal, body, progress)
                progress("result", result)
            except OpsError as error:
                progress("error", {"code": error.code, "message": str(error)})
            except Exception:
                _LOG.exception("运营会话执行失败")
                progress("error", {"code": "internal_error", "message": "会话执行失败"})
            finally:
                loop.call_soon_threadsafe(frames.put_nowait, None)

        # 客户端断开后，已交给单写者的会话依然会完成并保存追踪。
        application.state.writer.submit(run_chat)
        while (frame := await frames.get()) is not None:
            yield frame

    @application.exception_handler(OpsError)
    async def ops_error(_request: Request, error: OpsError) -> JSONResponse:
        status = _ERROR_STATUS.get(error.code, 400)
        return JSONResponse(
            {"error": {"code": error.code, "message": str(error)}},
            status_code=status,
            headers={"WWW-Authenticate": "Bearer"} if status == 401 else None,
        )

    @application.get("/models")
    async def list_models(principal: Principal = Depends(authenticate)) -> dict:
        return models.public()

    @application.get("/settings")
    async def settings() -> dict:
        return {"demo_login": demo_login}

    @application.get("/account")
    async def account(principal: Principal = Depends(authenticate)) -> dict:
        return {"id": principal.id, "role": _ACCOUNTS[principal.id]}

    @application.get("/players/{player_id}")
    async def player(player_id: str, principal: Principal = Depends(authenticate)) -> dict:
        return await dispatch(application.state.runtime.application.query_player, principal, player_id)

    @application.post("/workflows")
    async def start_workflow(body: WorkflowBody, principal: Principal = Depends(authenticate)) -> dict:
        return await dispatch(application.state.runtime.start_workflow, principal, body)

    @application.get("/workflows/{workflow_id}")
    async def workflow(workflow_id: _SessionId, principal: Principal = Depends(authenticate)) -> dict:
        return await dispatch(lambda: application.state.runtime.workflows().get(principal, workflow_id))

    @application.post("/workflows/{workflow_id}/resume")
    async def resume_workflow(
        workflow_id: _SessionId, body: WorkflowDecision, principal: Principal = Depends(authenticate)
    ) -> dict:
        return await dispatch(lambda: application.state.runtime.workflows().resume(
            principal, workflow_id, body.decision, body.reason
        ))

    @application.post("/chat", response_model=None)
    async def chat(
        body: ChatBody, request: Request, principal: Principal = Depends(authenticate),
    ) -> dict | StreamingResponse:
        models.resolve(body.model)
        media_types = request.headers.get("accept", "").lower().split(",")
        if any(value.partition(";")[0].strip() == "text/event-stream" for value in media_types):
            await dispatch(application.state.runtime.check_session, principal, body.session_id)
            return StreamingResponse(
                stream_chat(principal, body), media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )
        return await dispatch(application.state.runtime.chat, principal, body)

    @application.post("/propose")
    async def propose(body: ProposalBody, principal: Principal = Depends(authenticate)) -> dict:
        operation = await dispatch(
            application.state.runtime.application.submit_draft, principal, body.draft_id, body.idempotency_key
        )
        return asdict(operation)

    @application.post("/approve")
    async def approve(body: ApprovalBody, principal: Principal = Depends(authenticate)) -> dict:
        operation = await dispatch(
            application.state.runtime.application.approve, principal, body.ticket_id, body.decision, body.reason
        )
        return asdict(operation)

    @application.post("/revert")
    async def revert(body: ReversalBody, principal: Principal = Depends(authenticate)) -> dict:
        operation = await dispatch(
            application.state.runtime.application.revert, principal, body.compensation_id,
            body.reason, body.idempotency_key,
        )
        return asdict(operation)

    @application.get("/events")
    async def events(principal: Principal = Depends(authenticate)) -> dict:
        return await dispatch(application.state.runtime.events, principal)

    @application.get("/trace/{session_id}")
    async def trace(session_id: str, principal: Principal = Depends(authenticate)) -> dict:
        return await dispatch(application.state.runtime.trace, principal, session_id)

    @application.get("/metrics")
    async def metrics(principal: Principal = Depends(authenticate)) -> dict:
        if _ACCOUNTS[principal.id] != "ops_lead":
            raise OpsError("forbidden", "需要主管身份查看聚合统计")
        return await dispatch(application.state.runtime.traces.metrics)

    frontend = Path(__file__).resolve().parents[1] / "web" / "dist"
    if (frontend / "index.html").is_file():
        application.mount("/", StaticFiles(directory=frontend, html=True), name="workbench")

    return application


app = create_app(os.environ.get("OPS_DB_PATH", "ops.db"))
