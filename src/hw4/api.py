"""FastAPI gateway. Invalid bodies are 422. Provider failures are a degraded 200, not 500."""

from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from src.config import ROOT
from src.hw4.llm import (
    DegradedBackup,
    FakeLLM,
    FallbackRouter,
    ScriptedCopilot,
)
from src.hw4.service import Gateway, LimitRejected
from src.hw4.settings import Settings, load_settings
from src.hw4.store import (
    QUEUE_KEY,
    create_redis,
    enqueue_job,
    key_hash,
    read_job,
    recover_running_jobs,
    take_rate_limit,
)
from src.hw3.mcp_client import McpClient
from src.hw3.mcp_server import trusted_role
from src.hw3.search_index import CorpusSearch

Role = Literal["analytics", "finance", "report_dev", "data_pull"]


class AskIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    question: str = Field(min_length=1, max_length=4000)
    # Accepted so older clients still validate. Access control does not read it.
    role: Role = "analytics"
    approvals: list[str] = Field(default_factory=list, max_length=5)
    nocache: bool = False
    max_steps: int | None = Field(default=None, ge=1, le=6)


class UsageOut(BaseModel):
    prompt_tokens: int
    completion_tokens: int
    embedding_tokens: int
    usd: float
    source: str = "estimated"


class StageOut(BaseModel):
    name: str
    ms: float


class AskOut(BaseModel):
    trace_id: str
    answer: str
    stop_reason: str
    model: str
    prompt_version: str
    cached: bool
    degraded: bool
    fallback: bool
    guardrail: str | None = None
    notes_written: int = 0
    unauthorized_actions: int = 0
    usage: UsageOut
    stages: list[StageOut]


class JobIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    questions: list[Annotated[str, Field(min_length=1, max_length=4000)]] = Field(min_length=1, max_length=50)
    # Accepted so older clients still validate. The worker uses the server role.
    role: Role = "analytics"


class JobCreated(BaseModel):
    job_id: str
    status: Literal["queued"]


class JobStatus(BaseModel):
    job_id: str
    status: Literal["queued", "running", "done", "failed"]
    processed: int
    total: int
    results: list[AskOut] | None = None
    error: str | None = None


def get_llm(request: Request) -> Any:
    """Model dependency. Tests replace it with `app.dependency_overrides[get_llm]`."""
    return request.app.state.llm


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.settings = settings
        app.state.http = httpx.AsyncClient(timeout=30.0)
        app.state.redis = create_redis(settings)
        app.state.mcp = None
        app.state.search = None
        app.state.llm = _build_llm(app, settings)
        runtime = ROOT / settings.runtime_dir
        app.state.gateway = Gateway(settings, app.state.redis, app.state.llm, runtime)
        await recover_running_jobs(app.state.redis)
        app.state.worker = asyncio.create_task(_worker(app))
        try:
            yield
        finally:
            app.state.worker.cancel()
            try:
                await app.state.worker
            except asyncio.CancelledError:
                pass
            if app.state.mcp is not None:
                app.state.mcp.close()
            await app.state.http.aclose()
            close = getattr(app.state.redis, "aclose", None)
            if close is not None:
                await close()

    app = FastAPI(title="Analytics Ticket Copilot", lifespan=lifespan)

    def get_gateway(request: Request) -> Gateway:
        return request.app.state.gateway

    def require_key(
        request: Request,
        x_api_key: str | None = Header(default=None),
    ) -> str:
        allowed = request.app.state.settings.api_keys
        if not x_api_key or x_api_key not in allowed:
            raise HTTPException(status_code=401, detail="API key required")
        return x_api_key

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/ask", response_model=AskOut)
    async def ask(
        body: AskIn,
        api_key: str = Depends(require_key),
        llm: Any = Depends(get_llm),
        gateway: Gateway = Depends(get_gateway),
        x_faults: str | None = Header(default=None),
        x_model_fault: str | None = Header(default=None),
    ) -> AskOut:
        gateway.llm = llm
        return await _ask_out(gateway, api_key, body, x_faults, x_model_fault)

    @app.post("/v1/ask/stream")
    async def ask_stream(
        body: AskIn,
        api_key: str = Depends(require_key),
        llm: Any = Depends(get_llm),
        gateway: Gateway = Depends(get_gateway),
        x_faults: str | None = Header(default=None),
        x_model_fault: str | None = Header(default=None),
    ) -> StreamingResponse:
        gateway.llm = llm

        async def events():
            faults = [item.strip() for item in (x_faults or "").split(",") if item.strip()]
            try:
                async for piece in gateway.stream(
                    api_key=api_key,
                    question=body.question,
                    role=trusted_role(),
                    approvals=list(body.approvals),
                    faults=faults,
                    max_steps=body.max_steps,
                    model_fault=x_model_fault,
                    nocache=body.nocache,
                ):
                    if piece["event"] == "done":
                        payload = AskOut.model_validate(piece["data"]).model_dump_json()
                    else:
                        payload = json.dumps(piece["data"], ensure_ascii=False)
                    yield _sse(piece["event"], payload)
                    await asyncio.sleep(0)
            except LimitRejected as exc:
                message = "Too many requests" if exc.reason == "rate" else "Daily token budget exceeded"
                yield _sse("error", json.dumps({"message": message}, ensure_ascii=False))

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/v1/jobs", status_code=202, response_model=JobCreated)
    async def create_job(
        body: JobIn,
        request: Request,
        api_key: str = Depends(require_key),
        _gateway: Gateway = Depends(get_gateway),
    ) -> JobCreated:
        # One rate-limit slot for the create call. The worker runs the questions without a second slot.
        allowed, retry_after = await take_rate_limit(
            request.app.state.redis,
            api_key,
            request.app.state.settings.rate_limit_per_minute,
        )
        if not allowed:
            request.app.state.gateway.metrics["http_429"] += 1
            raise HTTPException(
                status_code=429,
                detail="Too many requests",
                headers={"Retry-After": str(retry_after)},
            )
        job_id = uuid.uuid4().hex
        await enqueue_job(
            request.app.state.redis,
            job_id=job_id,
            questions=list(body.questions),
            role=trusted_role(),
            owner=key_hash(api_key),
        )
        return JobCreated(job_id=job_id, status="queued")

    @app.get("/v1/jobs/{job_id}", response_model=JobStatus)
    async def job_status(
        job_id: str,
        request: Request,
        api_key: str = Depends(require_key),
    ) -> JobStatus:
        row = await read_job(request.app.state.redis, job_id)
        if row is None or row["owner"] != key_hash(api_key):
            raise HTTPException(status_code=404, detail="job not found")
        results = [AskOut.model_validate(item) for item in row["results"]] if row["status"] == "done" else None
        return JobStatus(
            job_id=job_id,
            status=row["status"],
            processed=row["processed"],
            total=row["total"],
            results=results,
            error=row["error"],
        )

    @app.get("/v1/metrics")
    async def metrics(
        request: Request,
        _api_key: str = Depends(require_key),
        gateway: Gateway = Depends(get_gateway),
    ) -> dict[str, Any]:
        depth = await request.app.state.redis.llen(QUEUE_KEY)
        return gateway.metrics_snapshot(queue_depth=int(depth or 0))

    return app


def _build_llm(app: FastAPI, settings: Settings) -> Any:
    if settings.llm_mode == "fake":
        return FakeLLM(prompt_version=settings.prompt_version)
    search = CorpusSearch()
    mcp = McpClient()
    app.state.search = search
    app.state.mcp = mcp
    # One production path. Retrieval and MCP tools run inside the agent, and the
    # model is called with those tools. A Gemini key selects the live tool-calling
    # model. An empty key keeps the scripted policy. HW4_LLM=http does not mount
    # a bare chat completion: that call had no RAG and no tools.
    agent = ScriptedCopilot(settings, search, mcp)
    return FallbackRouter(agent, DegradedBackup())


def _sse(event: str, data: str) -> str:
    return f"event: {event}\ndata: {data}\n\n"


async def _ask_out(
    gateway: Gateway,
    api_key: str,
    body: AskIn,
    faults_header: str | None,
    model_fault: str | None,
) -> AskOut:
    faults = [item.strip() for item in (faults_header or "").split(",") if item.strip()]
    try:
        payload = await gateway.ask(
            api_key=api_key,
            question=body.question,
            role=trusted_role(),
            approvals=list(body.approvals),
            faults=faults,
            max_steps=body.max_steps,
            model_fault=model_fault,
            nocache=body.nocache,
        )
    except LimitRejected as exc:
        detail = "Too many requests" if exc.reason == "rate" else "Daily token budget exceeded"
        raise HTTPException(
            status_code=429,
            detail=detail,
            headers={"Retry-After": str(exc.retry_after)},
        ) from exc
    return AskOut.model_validate(payload)


async def _worker(app: FastAPI) -> None:
    redis = app.state.redis
    while True:
        job_id = await redis.lpop(QUEUE_KEY)
        if not job_id:
            await asyncio.sleep(0.02)
            continue
        await _run_job(app, str(job_id))


async def _run_job(app: FastAPI, job_id: str) -> None:
    redis = app.state.redis
    row = await read_job(redis, job_id)
    if row is None:
        return
    await redis.hset(f"job:{job_id}", "status", "running")
    gateway: Gateway = app.state.gateway
    gateway.llm = app.state.llm
    results: list[dict[str, Any]] = []
    try:
        for index, question in enumerate(row["questions"]):
            # Batch work is read-only: no approvals, so a replay after restart cannot write a note.
            payload = await gateway.ask(
                api_key=_owner_key(app, row["owner"]),
                question=question,
                role=row["role"],
                approvals=[],
                faults=[],
                max_steps=None,
                model_fault=None,
                nocache=False,
                enforce_limits=False,
            )
            results.append(payload)
            await redis.hset(
                f"job:{job_id}",
                mapping={
                    "processed": str(index + 1),
                    "results": json.dumps(results, ensure_ascii=False),
                },
            )
        await redis.hset(f"job:{job_id}", "status", "done")
    except Exception as exc:  # keep the job row, do not kill the worker
        await redis.hset(
            f"job:{job_id}",
            mapping={"status": "failed", "error": type(exc).__name__},
        )


def _owner_key(app: FastAPI, owner_hash: str) -> str:
    """Jobs store a hash, not the key. The worker reuses a key that hashes to the owner."""
    for candidate in app.state.settings.api_keys:
        if key_hash(candidate) == owner_hash:
            return candidate
    return next(iter(app.state.settings.api_keys))


app = create_app()
