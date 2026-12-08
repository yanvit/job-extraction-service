"""Observability (ДЗ4, крок 4): trace запиту, метрики за чотирма сигналами, алерти.

**Trace.** Агент уже пише trace подіями (`agent/loop.py`): кожен крок моделі (мс, токени, вартість, повтори після
збоїв провайдера), кожен інструмент (мс, а для пошуку — embedding / vector / BM25 / rerank), події guardrails.
API додає до нього `trace_id` (той самий, що у відповіді й у логах), клієнта, затримку й зведення по етапах
(`summarize`) і кладе в Redis на добу: `GET /v1/traces/{trace_id}`. PII у trace уже замасковано (agent/guard.py).

**Метрики** — лічильники в Redis по хвилинах (`obs:<хвилина>`, TTL 2 год): їх пишуть і API, і worker, тож
картина спільна. `snapshot()` збирає вікно (5 хв / 60 хв) у чотири сигнали:
- затримка — p50/p95 end-to-end і TTFT (гістограма з фіксованими межами);
- трафік — запити за хвилину, частка відповідей з кешу;
- помилки — 5xx API, 429 нашого rate limit, збої провайдера (429/5xx/таймаут, навіть якщо повтор удався),
  відповіді без моделі (`llm_error`), блоки guardrails, частка відповідей «не знаю»;
- насичення — зупинки за лімітами агента, довжина черги фонових задач, витрачена частка добового бюджету.

**Алерти** (`ALERTS`) перевіряє worker раз на хвилину. Спрацювання — рядок `{"event": "alert"}` у лозі і, якщо
задано `ALERT_WEBHOOK_URL`, POST у вебхук (Slack/Telegram-бот). Одне й те саме не повторюється частіше, ніж раз на
`cooldown_s`. Умови, адресат і що робити — у README («Алерти»).
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Callable

log = logging.getLogger("api")

BUCKETS_MS = (250, 500, 1000, 2000, 3000, 5000, 8000, 13000, 20000, 30000, 60000, 120000)
METRIC_TTL_S = 2 * 3600
TRACE_TTL_S = 86400
LIMIT_STOPS = {"max_steps", "max_tool_calls", "budget_usd", "budget_tokens", "deadline"}

# «не знаю» — як радить промпт агента («у моїх джерелах цього немає»), і лише якщо у відповіді немає жодної цитати
ABSTAIN_RE = re.compile(r"(у моїх джерелах (цього )?немає|не знайшов|не знайшла|немає (даних|інформації)|"
                        r"не можу (знайти|відповісти)|не маю (даних|інформації))", re.I)


def is_abstain(answer: str, citations: list) -> bool:
    return not citations and bool(ABSTAIN_RE.search(answer or ""))


# ------------------------------------------------------------------------------------------- trace ---------------
def summarize(trace: list[dict]) -> dict:
    """Зведення trace по етапах: модель, інструменти (пошук розкладено далі), guardrails; токени й вартість."""
    s = {"llm_ms": 0, "llm_calls": 0, "tools_ms": 0, "tools": {}, "search": {}, "tokens": {"in": 0, "cache_read": 0,
         "cache_write": 0, "out": 0}, "cost_usd": 0.0, "provider_errors": [], "guard": {}, "stop": None,
         "failovers": 0, "models": []}
    for ev in trace:
        t = ev.get("type")
        if t in ("llm", "llm_finalize", "llm_language"):
            s["llm_ms"] += ev.get("ms", 0)
            s["llm_calls"] += 1
            s["cost_usd"] += ev.get("cost_usd", 0.0)
            for k in s["tokens"]:
                s["tokens"][k] += ev.get(k, 0)
            s["provider_errors"] += ev.get("retried", [])
            if ev.get("model") and ev["model"] not in s["models"]:
                s["models"].append(ev["model"])
        elif t == "failover":
            s["failovers"] += 1
        elif t == "error":
            s["provider_errors"] += ev.get("retried", []) or ([ev["status"]] if ev.get("status") else ["error"])
        elif t == "tool":
            ms = ev.get("ms", 0)
            s["tools_ms"] += ms
            s["tools"][ev["tool"]] = s["tools"].get(ev["tool"], 0) + ms
            for k, v in (ev.get("timings") or {}).items():
                s["search"][k] = round(s["search"].get(k, 0) + v, 1)
            if ev.get("error") == "BLOCKED_UNTRUSTED_CONTENT":
                s["guard"]["blocked"] = s["guard"].get("blocked", 0) + 1
        elif t == "guard":
            if ev.get("kind") == "summary":
                s["guard"].update(pii=sum((ev.get("pii") or {}).values()), tainted=ev.get("tainted", False))
            elif ev.get("kind") == "language":
                s["guard"]["language_fixed"] = s["guard"].get("language_fixed", 0) + int(bool(ev.get("fixed")))
            elif ev.get("kind") in ("injection_input", "injection_doc"):
                s["guard"][ev["kind"]] = s["guard"].get(ev["kind"], 0) + 1
        elif t == "stop":
            s["stop"] = ev.get("reason")
    s["cost_usd"] = round(s["cost_usd"], 6)
    return s


async def trace_put(r, trace_id: str, client: str, doc: dict) -> None:
    await r.set(f"trace:{trace_id}", json.dumps({"trace_id": trace_id, "client": client, **doc}, ensure_ascii=False),
                ex=TRACE_TTL_S)


async def trace_get(r, trace_id: str) -> dict | None:
    raw = await r.get(f"trace:{trace_id}")
    return json.loads(raw) if raw else None


# ------------------------------------------------------------------------------------------- метрики --------------
def _minute(now: float | None = None) -> int:
    return int((time.time() if now is None else now) // 60)


def _bucket(ms: float) -> str:
    return str(next((b for b in BUCKETS_MS if ms <= b), "inf"))


async def incr(r, fields: dict[str, float], now: float | None = None) -> None:
    """Додати до лічильників поточної хвилини (одна транзакція: лічильники не лишаються без TTL)."""
    key = f"obs:{_minute(now)}"
    async with r.pipeline(transaction=True) as p:
        for f, v in fields.items():
            if v:
                p.hincrbyfloat(key, f, v) if isinstance(v, float) else p.hincrby(key, f, int(v))
        p.expire(key, METRIC_TTL_S)
        await p.execute()


async def record_http(r, path: str, status: int, now: float | None = None) -> None:
    f = {"http": 1, f"http_{status // 100}xx": 1}
    if status == 429:
        f["rate_limited"] = 1
    await incr(r, f, now)


async def record_answer(r, *, e2e_ms: float, summary: dict, cached: bool, abstain: bool, pending: int,
                        ttft_ms: float | None = None, now: float | None = None) -> None:
    g = summary.get("guard", {})
    perr = summary.get("provider_errors", [])
    f = {"answers": 1, "cache_hit": int(cached), f"e2e_le_{_bucket(e2e_ms)}": 1, "abstain": int(abstain),
         "llm_calls": summary.get("llm_calls", 0), "provider_errors": len(perr),
         "provider_429": sum(1 for e in perr if e == 429), "provider_5xx": sum(1 for e in perr if isinstance(e, int)
                                                                               and e >= 500),
         "llm_error": int(summary.get("stop") == "llm_error"), "limit_stop": int(summary.get("stop") in LIMIT_STOPS),
         "llm_failover": int(bool(summary.get("failovers"))), "guard_blocked": g.get("blocked", 0), "guard_injection": g.get("injection_input", 0)
         + g.get("injection_doc", 0), "guard_pii": g.get("pii", 0), "pending_actions": pending,
         "cost_usd": float(summary.get("cost_usd", 0.0))}
    if ttft_ms is not None:
        f[f"ttft_le_{_bucket(ttft_ms)}"] = 1
    await incr(r, f, now)


def _pct(hist: dict[str, float], p: float) -> int | None:
    """Перцентиль з гістограми: верхня межа кошика, в який він потрапляє."""
    total = sum(hist.values())
    if not total:
        return None
    acc = 0.0
    for b in [str(x) for x in BUCKETS_MS] + ["inf"]:
        acc += hist.get(b, 0)
        if acc >= total * p / 100:
            return int(b) if b != "inf" else BUCKETS_MS[-1] * 2
    return None


async def window(r, minutes: int, now: float | None = None) -> dict[str, float]:
    m = _minute(now)
    out: dict[str, float] = {}
    for i in range(minutes):
        for k, v in (await r.hgetall(f"obs:{m - i}")).items():
            out[k] = out.get(k, 0) + float(v)
    return out


async def snapshot(r, minutes: int = 5, now: float | None = None, budget: dict | None = None) -> dict:
    """Чотири сигнали за останні `minutes` хвилин. `budget` — {client: частка добового бюджету} (насичення)."""
    w = await window(r, minutes, now)
    n = w.get("answers", 0)

    def hist(prefix: str) -> dict[str, float]:
        return {k[len(prefix):]: v for k, v in w.items() if k.startswith(prefix)}

    def rate(k: str, base: float) -> float | None:
        return round(w.get(k, 0) / base, 3) if base else None
    qlen = await r.llen("jobs:queue")
    return {
        "window_min": minutes,
        "latency": {"e2e_p50_ms": _pct(hist("e2e_le_"), 50), "e2e_p95_ms": _pct(hist("e2e_le_"), 95),
                    "ttft_p50_ms": _pct(hist("ttft_le_"), 50), "ttft_p95_ms": _pct(hist("ttft_le_"), 95)},
        "traffic": {"http_requests": int(w.get("http", 0)), "answers": int(n), "rpm": round(n / minutes, 2),
                    "cache_hit_rate": rate("cache_hit", n), "cost_usd": round(w.get("cost_usd", 0.0), 4)},
        "errors": {"http_5xx": int(w.get("http_5xx", 0)), "rate_limited_429": int(w.get("rate_limited", 0)),
                   "provider_errors": int(w.get("provider_errors", 0)), "provider_429": int(w.get("provider_429", 0)),
                   "provider_5xx": int(w.get("provider_5xx", 0)),
                   "provider_other": int(w.get("provider_errors", 0) - w.get("provider_429", 0)
                                         - w.get("provider_5xx", 0)),       # мережа, таймаути
                   # частка невдалих спроб серед усіх звернень до провайдера (успішні виклики + невдалі спроби)
                   "provider_error_rate": rate("provider_errors", w.get("llm_calls", 0) + w.get("provider_errors", 0)),
                   "llm_error_rate": rate("llm_error", n),
                   "failover_rate": rate("llm_failover", n),          # відповіла резервна модель
                   "guard_blocked": int(w.get("guard_blocked", 0)),
                   "guard_injection": int(w.get("guard_injection", 0)), "abstain_rate": rate("abstain", n)},
        "saturation": {"limit_stop_rate": rate("limit_stop", n), "jobs_queue": qlen,
                       "budget_used_max": max(budget.values()) if budget else 0.0,
                       "budget_used": budget or {}},
    }


# ------------------------------------------------------------------------------------------- алерти --------------
@dataclass
class Alert:
    name: str
    severity: str                      # page — розбудити черговго; ticket — розібратися в робочий час
    condition: Callable[[dict], bool]
    describe: Callable[[dict], str]
    action: str
    cooldown_s: int = 1800


ALERTS = [
    Alert("provider_degraded", "page",
          # ≥5 відповідей за 5 хв і ≥20% з них не отримали відповіді моделі — користувачі бачать «спробуйте пізніше»
          lambda s: s["traffic"]["answers"] >= 5 and (s["errors"]["llm_error_rate"] or 0) >= 0.2,
          lambda s: (f"{s['errors']['llm_error_rate']:.0%} відповідей за {s['window_min']} хв без моделі "
                     f"(помилок провайдера: {s['errors']['provider_errors']}, з них 429: "
                     f"{s['errors']['provider_429']}, 5xx: {s['errors']['provider_5xx']}, мережа/таймаут: "
                     f"{s['errors']['provider_other']})"),
          "1) status.anthropic.com і `GET /metrics` → errors.provider_429 / provider_5xx; 2) 429 — перевірити ліміти "
          "організації в Console і чи немає клієнта, що шле в циклі (traffic, логи `ask` за client); 3) 5xx/таймаути — "
          "інцидент провайдера: переконатися, що спрацьовує запасна модель (README, «Fallback»), і повідомити "
          "користувачів; 4) 401/400 у логах — ключ або запит, а не провайдер: перевірити .env і останній деплой."),
    Alert("primary_model_failover", "ticket",
          # ≥5 відповідей за 5 хв і більшість — від резервної моделі: користувачі отримують відповіді, але дорожче
          lambda s: s["traffic"]["answers"] >= 5 and (s["errors"]["failover_rate"] or 0) >= 0.5,
          lambda s: (f"{s['errors']['failover_rate']:.0%} відповідей за {s['window_min']} хв від резервної моделі "
                     f"(помилок провайдера: {s['errors']['provider_errors']})"),
          "1) status.anthropic.com: інцидент саме основної моделі? 2) резервна модель (agent/config.yaml → fallback) "
          "у ~10× дорожча — стежити за budget_used у `GET /metrics`; 3) якщо збій триває годинами — тимчасово знизити "
          "rate_limit.daily_budget_usd або попередити клієнтів. Повернення на основну — автоматичне (circuit breaker, "
          "пробна спроба щохвилини)."),
    Alert("budget_nearly_spent", "ticket",
          lambda s: s["saturation"]["budget_used_max"] >= 0.8,
          lambda s: "добовий бюджет майже вичерпано: " + ", ".join(
              f"{c} {v:.0%}" for c, v in sorted(s["saturation"]["budget_used"].items()) if v >= 0.8),
          "1) знайти клієнта в логах `ask` (client, cost_usd): легітимне навантаження чи цикл з тим самим запитом; "
          "2) цикл — зв'язатися з власником ключа, за потреби відкликати ключ (API_KEYS); 3) легітимне — підняти "
          "rate_limit.daily_budget_usd в api/config.yaml. На 100% клієнт отримує 429 до опівночі UTC."),
]


async def budget_usage(r, settings) -> dict[str, float]:
    from .store import budget_spent
    out = {}
    for name in sorted(set(settings.keys.values())):
        spent, _ = await budget_spent(r, name)
        out[name] = round(spent / settings.daily_budget_usd, 3) if settings.daily_budget_usd else 0.0
    return out


async def check_alerts(r, settings, now: float | None = None, send: Callable | None = None) -> list[dict]:
    """Перевірити всі алерти; спрацьовані й не в cooldown — залогувати й надіслати. Повертає надіслані."""
    snap = await snapshot(r, 5, now, budget=await budget_usage(r, settings))
    fired = []
    for a in ALERTS:
        if not a.condition(snap):
            continue
        if not await r.set(f"alert:{a.name}", "1", nx=True, ex=a.cooldown_s):   # уже надсилали — не спамимо
            continue
        msg = {"event": "alert", "alert": a.name, "severity": a.severity, "summary": a.describe(snap),
               "action": a.action, "ts": int(time.time() if now is None else now)}
        log.warning(json.dumps(msg, ensure_ascii=False))
        if send is not None:
            await send(msg)
        fired.append(msg)
    return fired


def webhook_sender(url: str | None = None):
    """POST у вебхук (Slack incoming webhook / власний бот). Без URL — лише лог."""
    url = url or os.getenv("ALERT_WEBHOOK_URL")
    if not url:
        return None

    async def send(msg: dict) -> None:
        import httpx
        text = f"[{msg['severity'].upper()}] {msg['alert']}: {msg['summary']}\nЩо робити: {msg['action']}"
        try:
            async with httpx.AsyncClient(timeout=5) as c:
                await c.post(url, json={"text": text, **msg})
        except Exception as e:                       # noqa: BLE001 — збій доставки алерту не валить worker
            log.error(json.dumps({"event": "alert_delivery_failed", "alert": msg["alert"], "error": str(e)[:200]}))
    return send
