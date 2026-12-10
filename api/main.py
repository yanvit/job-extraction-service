"""HTTP API над агентом (ДЗ4, крок 1).

    uvicorn api.main:app --port 8000          # або make api; docker compose up — разом з Redis і worker'ом

Ендпоінти (усі /v1/* — з заголовком X-API-Key або, якщо оператор увімкнув API_GUEST=1, з cookie гостя):
    POST /v1/guest                   гостьова сесія демо: httpOnly-cookie, свої менші ліміти (лише з API_GUEST=1)
    GET  /v1/me                      хто я: ім'я клієнта, гість чи ні, ліміти й залишок бюджету
    POST /v1/ask                     відповідь JSON
    POST /v1/ask/stream              відповідь стрімом (SSE): step / tool / text / done
    POST /v1/jobs                    202 + job_id: кілька питань у фоні (worker)
    GET  /v1/jobs/{job_id}           статус і результати
    POST /v1/actions/{id}/confirm    людина підтверджує дію з наслідками (лист)
    POST /v1/cv                      резюме (текст або PDF) → профіль для підбору вакансій; зберігається лише профіль
    GET  /v1/cv · DELETE /v1/cv      подивитись / видалити свій профіль
    GET  /v1/alerts                  сповіщення і стрічка «Нове для вас» (перед відповіддю — перевірка нових вакансій)
    POST /v1/alerts                  нове сповіщення: фільтри + необов'язковий поріг балу під резюме
    DELETE /v1/alerts/{alert_id}     видалити сповіщення
    GET  /health                     живий процес + Redis
    GET  /demo                       сторінка демо (статичний HTML; ключ вводить людина, у файлі його немає)

Залежності (`get_services`, `get_redis`) підміняються в тестах через app.dependency_overrides — тести не ходять у мережу.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import time
import uuid
from urllib.parse import urlsplit
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, AsyncIterator

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.sse import EventSourceResponse, ServerSentEvent

from agent.guard import redact

from . import links, obs, privacy, service, store
from .schemas import (ActionResult, AlertCreate, AskRequest, AskResponse, CVPatch, CVProfileOut, CVUpload, FailoverSwitch,
                      JobAccepted, JobRequest, JobStatus)
from .worker_refresh import REFRESH_LAST
from .settings import GUEST_COOKIE, GUEST_POOL, Settings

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
    alerts = asyncio.create_task(alert_loop(app.state.redis, settings))
    purge = asyncio.create_task(privacy.purge_loop(service.MEMORY_DIR, settings.guest_ttl_s)) if settings.guest else None
    yield
    alerts.cancel()
    if purge is not None:
        purge.cancel()
    await app.state.redis.aclose()
    if app.state.sdk is not None:
        await app.state.sdk.close()


async def alert_loop(redis, settings: Settings, every_s: float = 60) -> None:
    """Раз на хвилину — правила з obs.ALERTS. Крутиться і в API, і в worker'і: дубль не прийде, бо `alert:<name>`
    ставиться через SET NX на час cooldown."""
    send = obs.webhook_sender()
    while True:
        try:
            await obs.check_alerts(redis, settings, send=send)
        except Exception as e:                       # noqa: BLE001 — збій перевірки не валить сервіс
            log.error(json.dumps({"event": "alert_check_failed", "error": redact(str(e))[:300]}))
        await asyncio.sleep(every_s)


app = FastAPI(title="Job agent API", version="1.0", lifespan=lifespan)


@app.middleware("http")
async def http_metrics(request: Request, call_next):
    """Трафік і помилки на рівні HTTP: кожен запит → лічильник за статусом (429 і 5xx — окремо)."""
    try:
        response = await call_next(request)
        status = response.status_code
    except Exception:                                # необроблена помилка: її перетворить на 500 обробник нижче
        status, response = 500, None
        raise
    finally:
        if request.url.path not in ("/health", "/metrics", "/demo"):
            dep = request.app.dependency_overrides.get(get_redis)
            r = dep() if dep else getattr(request.app.state, "redis", None)
            if r is not None:
                try:
                    await obs.record_http(r, request.url.path, status)
                except Exception:                    # noqa: BLE001 — метрики не мають ламати відповідь
                    pass
    return response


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


def _same_origin(request: Request) -> bool:
    """Cookie браузер шле сам, тож запит з cookie приймаємо лише зі своєї сторінки. SameSite=Strict уже не дає чужому
    сайту надіслати cookie; перевірка Origin — другий шар (CSRF). Без Origin (curl, той самий origin у GET) — пропускаємо."""
    origin = request.headers.get("origin")
    return origin is None or urlsplit(origin).netloc == request.headers.get("host", request.url.netloc)


async def client_id(request: Request, x_api_key: Annotated[str | None, Header()] = None,
                    settings: Settings = Depends(get_settings)) -> str:
    """Ключ має перевагу. Без ключа — гість демо за підписаною cookie, але лише якщо оператор увімкнув API_GUEST=1."""
    client = settings.client_for(x_api_key)
    if client is None and x_api_key is None:
        client = settings.guest_for(request.cookies.get(GUEST_COOKIE))
        if client is not None and not _same_origin(request):
            raise HTTPException(403, "guest cookie is accepted only from this site")
    if client is None:
        raise HTTPException(401, "missing or unknown X-API-Key", headers={"WWW-Authenticate": "ApiKey"})
    return client


async def guard(client: str = Depends(client_id), redis=Depends(get_redis),
                settings: Settings = Depends(get_settings)) -> str:
    """Rate limit і добовий бюджет — до того, як витратити бодай токен. 429 з Retry-After. У гостя ліміти менші,
    і бюджет обмежений ще й спільною стелею всіх гостей."""
    rpm = settings.rpm_for(client)
    ok, count, retry = await store.hit_rate_limit(redis, client, rpm)
    if not ok:
        raise HTTPException(429, f"rate limit: {rpm} requests per minute", headers={"Retry-After": str(retry)})
    left, until_midnight = await service.budget_left(redis, settings, client)
    if left <= 0:
        detail = (f"guest daily budget is used up (${settings.budget_for(client):.2f} per guest, "
                  f"${settings.guest_pool_daily_usd:.2f} for all guests); use an API key"
                  if settings.is_guest(client) else f"daily budget ${settings.daily_budget_usd:.2f} is used up")
        raise HTTPException(429, detail, headers={"Retry-After": str(until_midnight)})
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
async def health(redis=Depends(get_redis), settings: Settings = Depends(get_settings)):
    try:
        await redis.ping()
        out = {"status": "ok", "redis": "ok", "guest_mode": settings.guest}
        if settings.vacancy_live:                    # коли востаннє оновлено вакансії і чи всі джерела відповіли
            last = await redis.get(REFRESH_LAST)
            out["vacancies"] = {"live": True, "last_refresh": json.loads(last) if last else None}
        return out
    except Exception as e:                           # noqa: BLE001
        return JSONResponse({"status": "degraded", "redis": f"{type(e).__name__}"}, status_code=503)


DEMO_PAGE = Path(__file__).parent / "static" / "demo.html"


@app.get("/demo", include_in_schema=False)
async def demo():
    """Демо-UI поверх цих самих ендпоінтів: стрім, підтвердження дії, trace, метрики, фонова задача."""
    return FileResponse(DEMO_PAGE, media_type="text/html")


@app.post("/v1/guest")
async def guest_session(request: Request, response: Response, redis=Depends(get_redis),
                        settings: Settings = Depends(get_settings)):
    """Гостьова сесія для демо без ключа. Вимкнено (404), доки оператор не задасть API_GUEST=1. id випадковий,
    підписаний HMAC; cookie httpOnly (JS її не бачить) і SameSite=Strict. Нових гостей з однієї IP — не більше
    guest.new_per_minute_per_ip, а сумарний бюджет усіх гостей обмежений pool_daily_budget_usd."""
    if not settings.guest:
        raise HTTPException(404, "guest mode is off (API_GUEST)")
    if not _same_origin(request):
        raise HTTPException(403, "guest sessions are created only from this site")
    ip = request.client.host if request.client else "unknown"
    ok, _, retry = await store.hit_rate_limit(redis, f"guest-new:{ip}", settings.guest_new_per_minute)
    if not ok:
        raise HTTPException(429, "too many new guest sessions from this address", headers={"Retry-After": str(retry)})
    gid = secrets.token_hex(8)
    response.set_cookie(GUEST_COOKIE, settings.guest_cookie(gid), max_age=settings.guest_ttl_s, httponly=True,
                        samesite="strict", secure=request.url.scheme == "https", path="/")
    return {"client": "guest-" + gid, "guest": True, "requests_per_minute": settings.guest_rpm,
            "daily_budget_usd": settings.guest_daily_budget_usd, "expires_in_s": settings.guest_ttl_s}


@app.get("/v1/me")
async def me(client: Annotated[str, Depends(client_id)], svc: Svc, redis=Depends(get_redis),
             settings: Settings = Depends(get_settings)):
    """Хто я і скільки лишилось: для UI (ім'я, гість чи ключ, адмін, ліміт запитів, залишок бюджету на сьогодні)."""
    left, _ = await service.budget_left(redis, settings, client)
    guest = settings.is_guest(client)
    return {"client": client, "guest": guest, "admin": client in settings.admins and not guest,
            "requests_per_minute": settings.rpm_for(client), "daily_budget_usd": settings.budget_for(client),
            "budget_left_usd": round(max(0.0, left), 4),
            "failover_controls": settings.demo_faults and client in settings.admins and not guest,
            "failover_mode": svc.agent.executor.faults.llm_mode()}


@app.post("/v1/cv", response_model=CVProfileOut)
async def cv_upload(req: CVUpload, client: Client, svc: Svc):
    """Резюме → профіль (навички, досвід, рівень, англійська, ролі). Контакти маскуються до моделі, сирий текст не
    зберігається ніде (agent/cv.py). Виклик моделі платний — рахується в добовий бюджет клієнта, як /v1/ask."""
    import base64

    from agent.cv import CVError, ProfileStore, extract_profile, pdf_text
    try:
        text = req.text or pdf_text(base64.b64decode(req.pdf_base64, validate=True))
    except CVError as e:
        raise HTTPException(422, str(e))
    except ValueError:
        raise HTTPException(422, "pdf_base64 is not valid base64")
    try:
        profile, cost = await asyncio.to_thread(extract_profile, text, svc.cv_extractor())
    except CVError as e:
        raise HTTPException(422, str(e))
    finally:
        del text                                     # сирий текст далі не потрібен і ніде не лишається
    await store.budget_add(svc.redis, client, cost)
    if svc.settings.is_guest(client):
        await store.budget_add(svc.redis, GUEST_POOL, cost)
    saved = ProfileStore(client, root=svc.memory_root).save(profile)
    log.info(json.dumps({"event": "cv", "client": client, "skills": len(profile.skills), "cost_usd": cost}))
    return {**saved, "cost_usd": cost}


@app.get("/v1/cv", response_model=CVProfileOut)
async def cv_get(client: Annotated[str, Depends(client_id)], svc: Svc):
    from agent.cv import ProfileStore
    rec = ProfileStore(client, root=svc.memory_root).load()
    if rec is None:
        raise HTTPException(404, "no CV uploaded")
    return rec


@app.patch("/v1/cv", response_model=CVProfileOut)
async def cv_patch(req: CVPatch, client: Annotated[str, Depends(client_id)], svc: Svc):
    """Людина виправляє профіль руками (навички, рівень, англійська…). Модель тут не бере участі: ні виклику, ні
    вартості. Це той самий шлях, що й завантаження: профіль задає лише людина через API (agent/tools.py)."""
    from pydantic import ValidationError

    from agent.cv import CVProfile, ProfileStore
    store_ = ProfileStore(client, root=svc.memory_root)
    rec = store_.load()
    if rec is None:
        raise HTTPException(404, "no CV uploaded")
    try:
        merged = CVProfile.model_validate({**rec["profile"], **req.model_dump(exclude_unset=True)})
    except ValidationError as e:
        raise HTTPException(422, "; ".join(f"{'.'.join(map(str, x['loc']))}: {x['msg']}" for x in e.errors()[:3]))
    return {**store_.save(merged), "cost_usd": 0.0}


@app.post("/v1/admin/failover")
async def admin_failover(req: FailoverSwitch, client: Annotated[str, Depends(client_id)], svc: Svc):
    """Демо failover кнопкою: `primary` — основна модель «лежить» (HTTP 503), відповідає резервна; `all` — лежать усі,
    чесна відмова з Retry-After; `off` — повернути. Лише адмін (API_ADMINS) і лише з API_DEMO_FAULTS=1: це міняє
    поведінку для всіх клієнтів цього процесу, тож у продакшні вимкнено — як і FAULTS, задається оператором."""
    s = svc.settings
    if not s.demo_faults:
        raise HTTPException(404, "not found")
    if client not in s.admins or s.is_guest(client):
        raise HTTPException(403, "failover switch is for admins (API_ADMINS)")
    svc.agent.executor.faults.set_llm_mode(req.mode)
    reset = getattr(svc.agent.llm, "reset", None)
    if reset:
        reset()                                      # кнопка «повернути»: без очікування cooldown circuit breaker
    log.info(json.dumps({"event": "failover_switch", "client": client, "mode": req.mode}))
    return {"mode": req.mode}


@app.get("/v1/matches")
async def matches_get(client: Annotated[str, Depends(client_id)], svc: Svc, limit: int = 8, stack: str | None = None,
                      work_format: str | None = None):
    """Найкращі відкриті вакансії під профіль клієнта: бал, складові, навички, перешкоди. Без LLM і без витрат: бал
    рахує код (agent/match.py), тож демо перераховує його одразу після кожної правки профілю."""
    from agent.cv import CVProfile, ProfileStore
    from agent.match import WEIGHTS, match
    rec = ProfileStore(client, root=svc.memory_root).load()
    if rec is None:
        raise HTTPException(404, "no CV uploaded")
    out = match(links._vacancies(), CVProfile.model_validate(rec["profile"]), stack=stack, work_format=work_format,
                limit=max(1, min(limit, 20)))
    for m in out["matches"]:                         # посилання для картки; поля бази, не вигадка моделі
        row = links._row(m["id"]) or {}
        m["url"] = row.get("url") if str(row.get("url") or "").startswith(("https://", "http://")) else None
    return {**out, "weights": WEIGHTS, "profile_updated_at": rec["updated_at"]}


@app.delete("/v1/me/data")
async def erase_my_data(client: Annotated[str, Depends(client_id)], svc: Svc):
    """«Видалити мої дані»: профіль CV, пам'ять агента, сповіщення й історія розмов цього клієнта. Бюджет і лічильники
    лишаються (це облік витрат, не дані користувача), листи в outbox — теж: вони вже «надіслані»."""
    files = privacy.erase_client(client, svc.memory_root)
    sessions = await privacy.erase_sessions(svc.redis, client)
    log.info(json.dumps({"event": "erase", "client": client, "files": sum(files.values()), "sessions": sessions}))
    return {"deleted": {**files, "sessions": sessions}}


@app.delete("/v1/cv")
async def cv_delete(client: Annotated[str, Depends(client_id)], svc: Svc):
    from agent.cv import ProfileStore
    return {"deleted": ProfileStore(client, root=svc.memory_root).delete()}


def _alerts(client: str, svc) -> tuple:
    from agent.alerts import AlertStore
    from agent.cv import ProfileStore
    rec = ProfileStore(client, root=svc.memory_root).load()
    return AlertStore(client, root=svc.memory_root), (rec["profile"] if rec else None)


@app.get("/v1/alerts")
async def alerts_get(client: Annotated[str, Depends(client_id)], svc: Svc):
    """Сповіщення і нові вакансії за ними. Перевірка — без LLM (SQL + agent/match.py), тож безкоштовна."""
    st, profile = _alerts(client, svc)
    await asyncio.to_thread(st.check, profile)
    return st.summary(feed_limit=50)


@app.post("/v1/alerts")
async def alerts_add(req: AlertCreate, client: Annotated[str, Depends(client_id)], svc: Svc):
    """Сповіщення з форми: критерії вводить сама людина, тож перевірка «чи це сказав користувач» тут не потрібна."""
    from agent.alerts import AlertSpec
    from agent.tools import InvalidArguments
    try:
        spec = AlertSpec.model_validate(req.model_dump())
    except ValueError:
        raise HTTPException(422, "an alert needs at least one criterion")
    st, profile = _alerts(client, svc)
    if spec.min_score is not None and profile is None:
        raise HTTPException(422, "min_score needs a CV: upload it first")
    try:
        out = await asyncio.to_thread(st.add, spec, profile)
    except InvalidArguments as e:
        raise HTTPException(422, str(e))
    log.info(json.dumps({"event": "alert", "client": client, "status": out["status"], "criteria": out["criteria"]},
                        ensure_ascii=False))
    return out


@app.delete("/v1/alerts/{alert_id}")
async def alerts_delete(alert_id: str, client: Annotated[str, Depends(client_id)], svc: Svc):
    st, _ = _alerts(client, svc)
    return st.delete(alert_id)


@app.get("/", include_in_schema=False)
async def root():
    return RedirectResponse("/demo")


@app.post("/v1/ask", response_model=AskResponse)
async def ask(req: AskRequest, client: Client, svc: Svc, response: Response):
    out = await service.answer(svc, req.question, client, req.session_id)
    if out.get("retry_after_s"):                     # модель недоступна: 200 з чесною відповіддю + підказка, коли знову
        response.headers["Retry-After"] = str(out["retry_after_s"])
    return out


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


@app.get("/v1/traces/{trace_id}")
async def get_trace(trace_id: str, client: Annotated[str, Depends(client_id)], redis=Depends(get_redis)):
    """Trace запиту: етапи (модель, інструменти, пошук по стадіях, guardrails), токени, вартість. Лише власнику."""
    t = await obs.trace_get(redis, trace_id)
    if t is None or t["client"] != client:
        raise HTTPException(404, "trace not found or expired")
    return t


@app.get("/metrics")
async def metrics(client: Annotated[str, Depends(client_id)], redis=Depends(get_redis),
                  settings: Settings = Depends(get_settings), window: int = 5):
    """Чотири сигнали за останні `window` хвилин (1–60) і стан алертів. Лише для клієнтів з API_ADMINS."""
    if client not in settings.admins or settings.is_guest(client):
        raise HTTPException(403, "metrics are for admins (API_ADMINS)")
    budget = await obs.budget_usage(redis, settings)
    last5 = await obs.snapshot(redis, 5, budget=budget)          # алерти дивляться на останні 5 хв
    snap = last5 if window == 5 else await obs.snapshot(redis, max(1, min(window, 60)), budget=budget)
    snap["alerts"] = [{"name": a.name, "severity": a.severity, "firing": a.condition(last5)} for a in obs.ALERTS]
    return snap
