"""Розклад оновлення вакансій у worker'і (VACANCY_LIVE=1): коли запускати agent/vacancy_refresh.py і де лишити звіт.

- **Коли.** Ключ `vacancy_refresh:due` у Redis з TTL = інтервал. `SET NX` вдався → цей worker запускає прогін, і до
  кінця TTL ніхто інший не запустить: ні другий worker, ні цей самий після перезапуску. Після збою TTL коротший
  (`retry_min`): повтор буде, але не щохвилини.
- **Як.** Прогін іде в окремому потоці (`asyncio.to_thread`) як фонова задача: worker тим часом обробляє чергу
  задач. Поки прогін не завершився, новий не стартує.
- **Сповіщення.** Після вдалого прогону — перевірка сповіщень усіх клієнтів (agent/alerts.py → check_all): нові
  вакансії потрапляють у їхні стрічки «Нове для вас». Без LLM; збій перевірки не скасовує звіт прогону.
- **Звіт.** Останній звіт — у `vacancy_refresh:last` (його показує /health), подія `vacancy_refresh` — у лозі.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
from dataclasses import asdict
from typing import Callable

from agent.guard import redact

from .settings import Settings

REFRESH_DUE = "vacancy_refresh:due"
REFRESH_LAST = "vacancy_refresh:last"

log = logging.getLogger("api.worker")


def default_runner(settings: Settings) -> dict:
    from agent.vacancy_refresh import run
    rep = asdict(run(max_new=settings.refresh_max_new, max_cost_usd=settings.refresh_max_cost_usd))
    return rep | {"alerts": check_alerts()}


def check_alerts() -> dict:
    from agent.alerts import check_all
    try:
        return check_all()
    except Exception as e:                           # noqa: BLE001 — стрічки оновляться наступного разу
        return {"error": redact(f"{type(e).__name__}: {e}")[:200]}


class RefreshScheduler:
    def __init__(self, redis, settings: Settings, runner: Callable[[Settings], dict] = default_runner):
        self.redis, self.settings, self.runner = redis, settings, runner
        self.task: asyncio.Task | None = None

    async def tick(self) -> bool:
        """Викликається з циклу worker'а. True — якщо цього разу запущено прогін."""
        if not self.settings.vacancy_live or (self.task and not self.task.done()):
            return False
        ttl = max(1, int(self.settings.refresh_interval_h * 3600))
        if not await self.redis.set(REFRESH_DUE, dt.datetime.now(dt.timezone.utc).isoformat(), nx=True, ex=ttl):
            return False
        self.task = asyncio.create_task(self._run())
        return True

    async def _run(self) -> None:
        started = dt.datetime.now(dt.timezone.utc)
        try:
            rep = await asyncio.to_thread(self.runner, self.settings)
            rep |= {"status": "ok", "finished_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                    "duration_s": round((dt.datetime.now(dt.timezone.utc) - started).total_seconds(), 1)}
            await self.redis.set(REFRESH_LAST, json.dumps(rep, ensure_ascii=False))
            log.info(json.dumps({"event": "vacancy_refresh", **rep}, ensure_ascii=False))
        except Exception as e:                       # noqa: BLE001 — збій прогону не зупиняє worker
            err = redact(f"{type(e).__name__}: {e}")[:300]
            await self.redis.set(REFRESH_DUE, "retry", ex=max(1, int(self.settings.refresh_retry_min * 60)))
            await self.redis.set(REFRESH_LAST, json.dumps({"status": "failed", "error": err,
                                                           "finished_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}))
            log.error(json.dumps({"event": "vacancy_refresh_failed", "error": err}))

    async def wait(self) -> None:
        if self.task:
            await self.task
