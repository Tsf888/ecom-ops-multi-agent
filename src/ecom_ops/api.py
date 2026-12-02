import os
import re
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from typing import Literal
from uuid import UUID

import aiosqlite
import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .database import seed_database
from .knowledge import Knowledge
from .ledger import Conflict, Ledger
from .service import Service
from .sql_guard import SqlGuard
from .workflow import make_graph
from .settings import Settings
from .upstream import Upstream, bearer
from .retrieval import Retriever
from .intake import redact

STATIC = Path(__file__).resolve().parent / "static"


class TicketRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scenario: Literal["A", "B", "C", "D"] | None = None
    ticket_id: str | None = Field(None, pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    ticket_text: str | None = Field(None, min_length=1, max_length=3000)
    max_steps: int = Field(default=12, ge=1, le=50)


    @model_validator(mode="after")
    def require_source(self):
        if self.ticket_text is not None:
            self.ticket_text = self.ticket_text.strip()
        if bool(self.scenario) == bool(self.ticket_text or self.ticket_id):
            raise ValueError("请选择一个演练或提供工单文字、编号。")
        return self


class ResumeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["approve", "revise", "reject"]
    note: str = Field(default="", max_length=500)
    amount_yuan: Decimal | None = Field(default=None, gt=0, max_digits=9, decimal_places=2)
    approval_id: str | None = Field(default=None, max_length=90)

    def decision_data(self, scenario):
        note = redact(self.note.strip())
        amount = self.amount_yuan
        if self.decision == "revise":
            if not note:
                raise HTTPException(422, "改额重拟需要填写修改意见。")
            pattern = r"([-−]?\d+(?:\.\d+)?)\s*元"
            stated = re.findall(pattern, note)
            targets = re.findall(r"(?:改为|改成|调整为|调整至|降至|核定为)\s*" + pattern, note)
            choices = {Decimal(v.replace("−", "-")) for v in (targets or stated)}
            if scenario == "D" and (amount is not None or choices):
                raise HTTPException(422, "物流标记工单不能改为赔付动作。")
            if len(choices) > 1 or (choices and amount is not None and amount not in choices):
                raise HTTPException(422, "修改意见中的目标券额不明确或与输入不一致。")
            if choices:
                amount = choices.pop()
            if amount is not None and (not 0 < amount <= 9999999 or amount.as_tuple().exponent < -2):
                raise HTTPException(422, "券额须为正数，最多保留两位小数。")
        elif amount is not None:
            raise HTTPException(422, "只有改额重拟可提交新券额。")
        return {"decision": self.decision, "note": note, "amount_cents": int(amount * 100) if amount else None}


def create_app(state_dir: Path | None = None, *, settings: Settings | None = None, transport=None):
    @asynccontextmanager
    async def lifespan(app):
        cfg = settings or Settings.from_env()
        app.state.settings = cfg
        root = state_dir or Path(os.getenv("ECOM_STATE_DIR", ".state"))
        seed_database(root / "ecom_ops.sqlite3")
        ledger = Ledger(root / "actions.sqlite3")
        async with (aiosqlite.connect(root / "checkpoints.sqlite3") as conn,
                    httpx.AsyncClient(transport=transport, timeout=cfg.upstream_timeout_seconds, trust_env=False) as wire):
            saver = AsyncSqliteSaver(conn, serde=JsonPlusSerializer(allowed_msgpack_modules=[]))
            await saver.setup()
            guard, knowledge = SqlGuard(root / "ecom_ops.sqlite3"), Knowledge()
            upstream = Upstream(cfg, wire)
            retriever = Retriever(knowledge, cfg, wire)
            graph = make_graph(saver, guard, knowledge, ledger, upstream, retriever)
            app.state.service = Service(graph, ledger, root, guard, cfg)
            app.state.upstream = upstream
            yield

    app = FastAPI(title="电商履约异常协同处置台", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.middleware("http")
    async def caller_context(request, call_next):
        header = request.headers.get("authorization", "")
        if header and (not header.startswith("Bearer ") or not header[7:].strip()):
            return JSONResponse({"detail": "无效的租户认证头。"}, status_code=401)
        token = bearer.set(header[7:] if header else "")
        try:
            return await call_next(request)
        finally:
            bearer.reset(token)

    @app.exception_handler(Conflict)
    async def conflict(_, exc):
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.get("/")
    async def dashboard():
        return FileResponse(STATIC / "index.html")

    @app.get("/api/health")
    async def health():
        return {"application": "ecom-ops", "status": "ok", "mode": app.state.settings.upstream_mode, "retrieval": app.state.settings.embedding_backend}

    @app.get("/api/overview")
    async def overview():
        return await app.state.service.overview()

    @app.post("/api/tickets", status_code=201)
    async def new_ticket(request: TicketRequest, http: Request, response: Response):
        trace = http.headers.get("x-trace-id")
        if trace is not None and not re.fullmatch(r"[A-Za-z0-9._:-]{1,96}", trace):
            raise HTTPException(422, "追踪号格式无效。")
        try:
            ticket = await app.state.service.create(request.scenario, request.max_steps, request.ticket_id, request.ticket_text, trace)
            response.headers["X-Trace-Id"] = ticket["trace_id"]
            return ticket
        except KeyError:
            raise HTTPException(404, "工单编号不存在。") from None

    @app.get("/api/tickets/{thread_id}")
    async def get_ticket(thread_id: UUID):
        try:
            return await app.state.service.view(str(thread_id))
        except KeyError:
            raise HTTPException(404, "工单不存在。") from None

    @app.post("/api/tickets/{thread_id}/resume")
    async def resume(thread_id: UUID, request: ResumeRequest):
        ticket = await get_ticket(thread_id)
        return await app.state.service.resume(str(thread_id), request.decision_data("D" if ticket.get("kind") == "batch" else ticket["scenario"]), request.approval_id)

    @app.post("/api/tickets/{thread_id}/retry")
    async def retry(thread_id: UUID):
        await get_ticket(thread_id)
        return await app.state.service.retry_gateway(str(thread_id))

    return app


app = create_app()
