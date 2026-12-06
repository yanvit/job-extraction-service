"""HTTP API над агентом (ДЗ4, крок 1).

    uvicorn api.main:app --port 8000          # або make api; docker compose up — разом з Redis і worker'ом

Ендпоінти (усі /v1/* — з заголовком X-API-Key):
    POST /v1/ask                     відповідь JSON
    POST /v1/ask/stream              відповідь стрімом (SSE): step / tool / text / done
    POST /v1/jobs                    202 + job_id: кілька питань у фоні (worker)
    GET  /v1/jobs/{job_id}           статус і результати
    POST /v1/actions/{id}/confirm    людина підтверджує дію з наслідками (лист)
    GET  /health                     живий процес + Redis

Залежності (`get_services`, `get_redis`) підміняються в тестах через app.dependency_overrides — тести не ходять у мережу.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from typing import Annotated, AsyncIterator

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.sse import EventSourceResponse, ServerSentEvent

from agent.guard import redact

from . import service, store
from .schemas import ActionResult, AskRequest, AskResponse, JobAccepted, JobRequest, JobStatus
from .settings import Settings

os.environ.setdefault("RAG_INDEX_COPY", "1")      # API і worker читають індекс одночасно — кожен свою копію
logging.basicConfig(level=logging.INFO, format="%(message)s")
log = logging.getLogger("api")


def build_services(settings: Settings, redis, sdk) -> service.Services:
    """Агент з agent/config.yaml, але з одним спільним AsyncAnthropic і без дискового кешу LLM."""
    from agent.build import build_agent
    from agent.llm import AnthropicChat
    from agent.loop import CFG, ROOT
    llm = AnthropicChat(CFG["model"], CFG["max_tokens"], sdk=sdk, prompt_cache=CFG.get("prompt_cache", False),
                        cache_dir=(ROOT / CFG["cache_dir"]) if settings.llm_disk_cache else None)
    svc = service.Services(settings, redis, build_agent(faults=settings.faults, llm=llm))
    if settings.warmup:
        warmup(svc)
    return svc


def warmup(svc: service.Services) -> None:
    """Завантажити embedding, reranker та індекс до першого запиту. Без цього перший пошук у свіжому контейнері
    (порожній кеш моделей) не вкладається в таймаут інструмента, і агент чесно відповідає «пошук недоступний»."""
    from agent.tools import SearchCorpusArgs, ToolContext
    t0 = time.monotonic()
    tool = svc.agent.executor.tools.get("search_corpus")
    if tool is not None:
        tool.fn(SearchCorpusArgs(query="військовий збір"), ToolContext())
    log.info(json.dumps({"event": "warmup", "ms": round((time.monotonic() - t0) * 1000)}))


@asynccontextmanager
async def lifespan(app: FastAPI):
    import redis.asyncio as aioredis
    settings = Settings.load()
    app.state.settings = settings
    app.state.redis = aioredis.Redis.from_url(settings.redis_url, decode_responses=True)
    app.state.sdk = None
    try:
        from agent.llm import make_async_sdk
        app.state.sdk = make_async_sdk()            # один AsyncAnthropic на весь процес
    except Exception as e:                           # noqa: BLE001 — без ключа API стартує (health, тести), /ask — 503
        log.warning(json.dumps({"event": "startup", "warning": f"no model client: {e}"}))
    app.state.services, app.state.services_lock = None, asyncio.Lock()
    if settings.warmup and app.state.sdk is not None:
        app.state.services = await asyncio.to_thread(build_services, settings, app.state.redis, app.state.sdk)
    yield
    await app.state.redis.aclose()
    if app.state.sdk is not None:
        await app.state.sdk.close()


app = FastAPI(title="Job agent API", version="1.0", lifespan=lifespan)


# ------------------------------------------------------------------ залежності ---------------------------------------
def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_redis(request: Request):
    return request.app.state.redis


async def get_services(request: Request, redis=Depends(get_redis),
                       settings: Settings = Depends(get_settings)) -> service.Services:
    st = request.app.state
    if st.services is None:
        if st.sdk is None:
            raise HTTPException(503, "model client is not configured (ANTHROPIC_API_KEY)")
        async with st.services_lock:                 # індекс і MCP-сервер вантажимо один раз, не на кожен запит
            if st.services is None:
                st.services = await asyncio.to_thread(build_services, settings, redis, st.sdk)
    return st.services


async def client_id(x_api_key: Annotated[str | None, Header()] = None,
                    settings: Settings = Depends(get_settings)) -> str:
    client = settings.client_for(x_api_key)
    if client is None:
        raise HTTPException(401, "missing or unknown X-API-Key", headers={"WWW-Authenticate": "ApiKey"})
    return client


async def guard(client: str = Depends(client_id), redis=Depends(get_redis),
                settings: Settings = Depends(get_settings)) -> str:
    """Rate limit і добовий бюджет — до того, як витратити бодай токен. 429 з Retry-After."""
    ok, count, retry = await store.hit_rate_limit(redis, client, settings.rpm)
    if not ok:
        raise HTTPException(429, f"rate limit: {settings.rpm} requests per minute",
                            headers={"Retry-After": str(retry)})
    spent, until_midnight = await store.budget_spent(redis, client)
    if spent >= settings.daily_budget_usd:
        raise HTTPException(429, f"daily budget ${settings.daily_budget_usd:.2f} is used up (${spent:.4f})",
                            headers={"Retry-After": str(until_midnight)})
    return client


Client = Annotated[str, Depends(guard)]
Svc = Annotated[service.Services, Depends(get_services)]


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception):
    """Непередбачена помилка — 500 з trace_id для пошуку в логах, без деталей усередині відповіді."""
    tid = uuid.uuid4().hex[:16]
    log.error(json.dumps({"event": "error", "trace_id": tid, "path": request.url.path,
                          "error": redact(f"{type(exc).__name__}: {exc}"[:500])}))
    return JSONResponse({"detail": "internal error", "trace_id": tid}, status_code=500)


# ------------------------------------------------------------------ ендпоінти ----------------------------------------
@app.get("/health")
async def health(redis=Depends(get_redis)):
    try:
        await redis.ping()
        return {"status": "ok", "redis": "ok"}
    except Exception as e:                           # noqa: BLE001
        return JSONResponse({"status": "degraded", "redis": f"{type(e).__name__}"}, status_code=503)


@app.post("/v1/ask", response_model=AskResponse)
async def ask(req: AskRequest, client: Client, svc: Svc):
    return await service.answer(svc, req.question, client, req.session_id)


@app.post("/v1/ask/stream", response_class=EventSourceResponse)
async def ask_stream(req: AskRequest, client: Client, svc: Svc) -> AsyncIterator[ServerSentEvent]:
    """Події: `step` (виклик моделі), `tool_start`/`tool` (інструмент), `text` (шматок відповіді), `done` (уся відповідь
    як у /v1/ask) або `error`. Якщо клієнт відʼєднався — задачу агента скасовуємо."""
    q: asyncio.Queue = asyncio.Queue()
    trace_id = service.new_trace_id()

    async def on_event(ev: dict) -> None:
        await q.put(ev)

    async def run() -> None:
        try:
            out = await service.answer(svc, req.question, client, req.session_id, on_event=on_event, trace_id=trace_id)
            await q.put({"type": "done", "result": AskResponse(**out).model_dump()})
        except Exception as e:                       # noqa: BLE001 — помилку віддаємо подією, стрім не обривається мовчки
            log.error(json.dumps({"event": "error", "trace_id": trace_id, "error": redact(f"{type(e).__name__}: {e}"[:500])}))
            await q.put({"type": "error", "detail": "internal error", "trace_id": trace_id})

    task = asyncio.create_task(run())
    t0 = time.monotonic()
    try:
        yield ServerSentEvent(event="start", data={"trace_id": trace_id})
        while True:
            ev = await q.get()
            kind = ev.pop("type")
            if kind == "text":
                ev["t_ms"] = round((time.monotonic() - t0) * 1000)
            yield ServerSentEvent(event=kind, data=ev)
            if kind in ("done", "error"):
                break
    finally:
        if not task.done():
            task.cancel()


@app.post("/v1/jobs", status_code=202, response_model=JobAccepted)
async def create_job(req: JobRequest, client: Client, redis=Depends(get_redis),
                     settings: Settings = Depends(get_settings)):
    if len(req.questions) > settings.max_job_questions:
        raise HTTPException(422, f"at most {settings.max_job_questions} questions")
    job_id = uuid.uuid4().hex
    now = time.time()
    await store.job_enqueue(redis, {"job_id": job_id, "client": client, "status": "queued", "questions": req.questions,
                                    "total": len(req.questions), "done": 0, "results": [], "error": None,
                                    "created_at": now}, settings.job_ttl_s)
    return JobAccepted(job_id=job_id, status_url=f"/v1/jobs/{job_id}")


@app.get("/v1/jobs/{job_id}", response_model=JobStatus)
async def get_job(job_id: str, client: Annotated[str, Depends(client_id)], redis=Depends(get_redis)):
    job = await store.job_get(redis, job_id)
    if job is None or job["client"] != client:        # чужа задача — як неіснуюча
        raise HTTPException(404, "job not found")
    return JobStatus(**{k: v for k, v in job.items() if k in JobStatus.model_fields})


@app.post("/v1/actions/{action_id}/confirm", response_model=ActionResult)
async def confirm(action_id: str, client: Annotated[str, Depends(client_id)], svc: Svc):
    out = await service.confirm_action(svc, action_id, client)
    if out is None:
        raise HTTPException(404, "action not found, expired or already confirmed")
    return out
