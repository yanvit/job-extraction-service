"""Спільна логіка для HTTP-ендпоінтів і worker'а: кеш → агент → облік бюджету → історія → відкладені дії."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path

from agent.loop import CFG as AGENT_CFG
from agent.loop import ROOT, Agent, EventCallback
from agent.alerts import AlertStore
from agent.cv import ProfileStore
from agent.memory import MEMORY_DIR, MemoryStore
from agent.tools import PendingConfirmation, ToolContext

from . import links, obs, store
from .settings import GUEST_POOL, Settings

log = logging.getLogger("api")
READ_ONLY_TOOLS = {"search_corpus", "find_vacancies", "get_vacancy"}
RETRY_AFTER_S = 60          # = fallback.cooldown_s: за стільки circuit breaker знову спробує основну модель


def index_version() -> str:
    """Версія корпусу й індексу для ключа кешу: зміна чанків чи налаштувань пошуку → нові ключі."""
    h = hashlib.sha256()
    for p in (ROOT / "data/processed/chunks_manifest.json", ROOT / "rag/config.yaml"):
        h.update(p.read_bytes() if p.exists() else b"-")
    return h.hexdigest()[:12]


@dataclass
class Services:
    settings: Settings
    redis: object
    agent: Agent
    index: str = field(default_factory=index_version)
    memory_root: Path = MEMORY_DIR
    outbox_dir: Path = ROOT / "data" / "outbox"
    cv_extract: object = None                        # agent.cv.Extract; None — створити при першому завантаженні CV

    def cv_extractor(self):
        if self.cv_extract is None:
            from agent.cv import make_extractor
            self.cv_extract = make_extractor()
        return self.cv_extract

    @property
    def model(self) -> str:
        return getattr(self.agent.llm, "model", AGENT_CFG["model"])


def new_trace_id() -> str:
    return uuid.uuid4().hex[:16]


async def answer(svc: Services, question: str, client: str, session_id: str | None = None,
                 on_event: EventCallback | None = None, trace_id: str | None = None) -> dict:
    s, r = svc.settings, svc.redis
    trace_id = trace_id or new_trace_id()
    t0 = time.monotonic()
    ttft: list[float] = []
    if on_event is not None:                         # TTFT — до першого шматка тексту, який побачить клієнт
        user_cb = on_event

        async def on_event(ev: dict) -> None:
            if ev.get("type") == "text" and not ttft:
                ttft.append((time.monotonic() - t0) * 1000)
            await user_cb(ev)
    memory = MemoryStore(client, root=svc.memory_root)
    profile = ProfileStore(client, root=svc.memory_root)          # резюме (лише профіль) — для match_vacancies
    alerts = AlertStore(client, root=svc.memory_root)             # сповіщення — для save_alert / list_alerts
    has_memory = bool(memory.load()) or profile.path.exists() or alerts.path.exists()
    history = await store.session_load(r, client, session_id) if session_id else []

    # кеш — лише для «загальних» запитів: без історії розмови, без пам'яті й резюме користувача, без збоїв (README)
    key = store.cache_key(question, model=svc.model, prompt=svc.agent.prompt_version, index=svc.index,
                          tools=list(svc.agent.executor.tools))
    cacheable_request = not history and not has_memory and not s.faults
    if cacheable_request:
        hit = await store.cache_get(r, key)
        if hit:
            if on_event:
                await on_event({"type": "text", "step": 1, "delta": hit["answer"]})
            e2e = (time.monotonic() - t0) * 1000
            await obs.record_answer(r, e2e_ms=e2e, summary={}, cached=True, pending=0,
                                    abstain=obs.is_abstain(hit["answer"], hit.get("citations", [])),
                                    ttft_ms=ttft[0] if ttft else None)
            log.info(json.dumps({"event": "ask", "trace_id": trace_id, "client": client, "cache": "hit",
                                 "e2e_ms": round(e2e)}))
            return {**hit, "cached": True, "trace_id": trace_id, "session_id": session_id, "cost_usd": 0.0,
                    "pending_actions": [], "links": links.resolve(hit.get("citations", [])), "vacancies": links.vacancies(hit.get("citations", []))}

    pending: list[dict] = []

    def approver(tool: str, args: dict) -> bool:
        """Через API людина підтверджує дію окремим запитом: тут дію лише відкладаємо, а не виконуємо."""
        aid = uuid.uuid4().hex[:16]
        pending.append({"action_id": aid, "tool": tool, "args": args, "expires_in_s": s.pending_ttl_s})
        raise PendingConfirmation(
            f"the action was sent to the user for confirmation (action_id {aid}). It is NOT performed yet. "
            "Tell the user it will be performed only after they confirm it; do not call this tool again.")

    ctx = ToolContext(approver=approver, session_id=session_id or trace_id, memory=memory, profile=profile, alerts=alerts,
                      outbox_dir=svc.outbox_dir,
                      user_texts=[m["content"] for m in history if m["role"] == "user" and isinstance(m["content"], str)])
    # ліміти агента застосовує API, а не клієнт: бюджет одного запиту не більший за залишок добового бюджету клієнта
    left, _ = await budget_left(r, s, client)
    limits = replace(svc.agent.limits, max_cost_usd=max(0.0, min(svc.agent.limits.max_cost_usd, left)))
    res = await svc.agent.arun(question, history=history, ctx=ctx, on_event=on_event, trace_id=trace_id,
                               limits=limits)

    await store.budget_add(r, client, res.cost_usd)
    if s.is_guest(client):
        await store.budget_add(r, GUEST_POOL, res.cost_usd)
    for p in pending:
        await store.action_put(r, p["action_id"], {"client": client, "tool": p["tool"], "args": p["args"],
                                                   "user_texts": ctx.user_texts, "trace_id": trace_id},
                               s.pending_ttl_s)
    if session_id:
        await store.session_save(r, client, session_id, res.messages, s.max_history, s.session_ttl_s)

    summary = obs.summarize(res.trace)
    degraded = ("provider_unavailable" if res.stop_reason == "llm_error"
                else "backup_model" if any(m != svc.model for m in summary["models"]) else None)
    out = {"answer": res.answer, "stop_reason": res.stop_reason, "partial": res.partial,
           "citations": res.citations, "steps": res.steps, "tools": res.tool_calls, "cost_usd": res.cost_usd,
           "cached": False, "trace_id": trace_id, "session_id": session_id, "pending_actions": pending,
           "degraded": degraded, "retry_after_s": RETRY_AFTER_S if degraded == "provider_unavailable" else None,
           "links": links.resolve(res.citations), "vacancies": links.vacancies(res.citations)}      # id цитат → справжні URL (api/links.py)

    # не кешуємо: помилки й часткові відповіді, вигадані цитати, будь-що з діями чи записом у пам'ять
    only_reads = all(c["tool"] in READ_ONLY_TOOLS and c["ok"] for c in res.tool_calls)
    # і не кешуємо відповіді з PII (чужі дані у спільному кеші) чи з підозрою на ін'єкцію
    clean = not res.guard.get("pii") and not res.guard.get("tainted")
    # і не кешуємо відповіді резервної моделі: ключ кешу — для основної, а збій мине за хвилини
    if (cacheable_request and res.stop_reason == "answered" and not res.bad_citations and only_reads and not pending
            and clean and not degraded):
        await store.cache_put(r, key, {k: out[k] for k in ("answer", "stop_reason", "partial", "citations", "steps",
                                                           "tools")}, s.cache_ttl_s)
    # observability: trace (PII уже замасковано агентом) і метрики — README «Observability»
    e2e = (time.monotonic() - t0) * 1000
    await obs.trace_put(r, trace_id, client, {"e2e_ms": round(e2e), "ttft_ms": round(ttft[0]) if ttft else None,
                                              "session_id": session_id, "summary": summary, "events": res.trace})
    await obs.record_answer(r, e2e_ms=e2e, summary=summary, cached=False, pending=len(pending),
                            abstain=obs.is_abstain(res.answer, res.citations), ttft_ms=ttft[0] if ttft else None)
    log.info(json.dumps({"event": "ask", "trace_id": trace_id, "client": client, "cache": "miss",
                         "e2e_ms": round(e2e), "llm_ms": summary["llm_ms"], "tools_ms": summary["tools_ms"],
                         "provider_errors": summary["provider_errors"], "models": summary["models"],
                         "degraded": degraded,
                         "stop": res.stop_reason, "steps": res.steps, "cost_usd": res.cost_usd,
                         "tools": [c["tool"] for c in res.tool_calls],
                         "guard": {"pii": sum(res.guard.get("pii", {}).values()),
                                   "injection_input": bool(res.guard.get("injection_input")),
                                   "injection_docs": len(res.guard.get("injection_docs", []))}}, ensure_ascii=False))
    return out


async def confirm_action(svc: Services, action_id: str, client: str) -> dict | None:
    """Людина підтвердила відкладену дію: виконуємо її через той самий Executor (валідація, precheck,
    ідемпотентність). Дія чужого клієнта — як неіснуюча."""
    a = await store.action_take(svc.redis, action_id)
    if a is None:
        return None
    if a["client"] != client:
        await store.action_put(svc.redis, action_id, a, svc.settings.pending_ttl_s)   # повертаємо власнику
        return None
    ctx = ToolContext(approver=lambda tool, args: True, session_id=a["trace_id"], outbox_dir=svc.outbox_dir,
                      memory=MemoryStore(client, root=svc.memory_root),
                      profile=ProfileStore(client, root=svc.memory_root),
                      alerts=AlertStore(client, root=svc.memory_root),
                      user_texts=list(a["user_texts"]))
    out = await svc.agent.executor.arun(a["tool"], a["args"], ctx)
    ok = not out.is_error
    return {"action_id": action_id, "tool": a["tool"], "ok": ok,
            "result": json.loads(out.content) if ok else None, "error": None if ok else out.content[:500]}


async def budget_left(r, s, client: str) -> tuple[float, int]:
    """Залишок добового бюджету клієнта ($) і секунд до опівночі UTC. Для гостя — ще й не більше за залишок
    спільної стелі всіх гостей."""
    spent, until_midnight = await store.budget_spent(r, client)
    left = s.budget_for(client) - spent
    if s.is_guest(client):
        pool, _ = await store.budget_spent(r, GUEST_POOL)
        left = min(left, s.guest_pool_daily_usd - pool)
    return left, until_midnight


async def run_job(svc: Services, job: dict) -> dict:
    """Фонова задача: кілька питань по черзі, з тим самим бюджетом клієнта. Статус оновлюється після кожного."""
    s = svc.settings
    job.update(status="running")
    await store.job_put(svc.redis, job, s.job_ttl_s)
    for q in job["questions"][len(job["results"]):]:          # після перезапуску — продовжуємо з наступного питання
        left, _ = await budget_left(svc.redis, s, job["client"])
        if left <= 0:
            job.update(status="failed", error="daily budget exceeded")
            break
        job["results"].append(await answer(svc, q, job["client"]))
        job["done"] = len(job["results"])
        await store.job_put(svc.redis, job, s.job_ttl_s)
        await asyncio.sleep(0)
    else:
        job.update(status="done")
    await store.job_put(svc.redis, job, s.job_ttl_s)
    return job
