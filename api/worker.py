"""Worker фонових задач: python -m api.worker (у compose — окремий сервіс).

Чому черга в Redis, а не FastAPI BackgroundTasks: BackgroundTasks живуть у процесі API — перезапуск чи падіння
сервера губить задачу, а клієнт вічно бачить `running`. Тут задача лежить у Redis:
- API кладе job_id у `jobs:queue` (LPUSH) і статус у `job:<id>`;
- worker забирає його через BLMOVE у `jobs:processing` — атомарно, задача не може зникнути «між» списками;
- після кожного питання результат зберігається в `job:<id>`;
- worker упав посеред задачі → при старті `job_recover` повертає все з `processing` у чергу, і задача
  продовжується з першого питання без відповіді (ті, на які вже відповіли, не перераховуються й не оплачуються).
Оновлення вакансій (VACANCY_LIVE=1) — тут же, за розкладом: api/worker_refresh.py.
Обмеження: розраховано на один worker (recover при старті забрав би задачі в іншого живого worker'а).
"""
from __future__ import annotations

import asyncio
import json
import logging
import signal
import time

from agent.guard import redact

from . import service, store
from .main import build_services
from .settings import Settings
from .worker_refresh import RefreshScheduler

log = logging.getLogger("api.worker")


async def process_one(svc: service.Services, job_id: str) -> None:
    job = await store.job_get(svc.redis, job_id)
    try:
        if job is None:                              # TTL минув — просто прибираємо
            return
        await service.run_job(svc, job)
        log.info(json.dumps({"event": "job", "job_id": job_id, "status": job["status"], "done": job["done"]}))
    except Exception as e:                           # noqa: BLE001 — помилка задачі не зупиняє worker
        job.update(status="failed", error=redact(f"{type(e).__name__}: {e}"[:300]))
        await store.job_put(svc.redis, job, svc.settings.job_ttl_s)
        log.error(json.dumps({"event": "job_error", "job_id": job_id, "error": job["error"]}))
    finally:
        await store.job_finish(svc.redis, job_id)


async def main(stop: asyncio.Event | None = None) -> None:
    import redis.asyncio as aioredis

    from agent.llm import make_async_sdk
    settings = Settings.load()
    redis = aioredis.Redis.from_url(settings.redis_url, decode_responses=True)
    sdk = make_async_sdk()
    svc = await asyncio.to_thread(build_services, settings, redis, sdk)
    stop = stop or asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    n = await store.job_recover(redis)
    log.info(json.dumps({"event": "worker_start", "recovered": n}))
    from . import obs
    send, next_check = obs.webhook_sender(), 0.0
    refresher = RefreshScheduler(redis, settings)    # VACANCY_LIVE=1: оновлення вакансій за розкладом (api/worker_refresh.py)
    while not stop.is_set():
        if time.monotonic() >= next_check:           # алерти й розклад оновлення — раз на хвилину (README «Алерти»)
            try:
                await obs.check_alerts(redis, settings, send=send)
            except Exception as e:                   # noqa: BLE001
                log.error(json.dumps({"event": "alert_check_failed", "error": redact(str(e))[:300]}))
            try:
                await refresher.tick()
            except Exception as e:                   # noqa: BLE001 — Redis недоступний: спробуємо за хвилину
                log.error(json.dumps({"event": "vacancy_refresh_tick_failed", "error": redact(str(e))[:300]}))
            next_check = time.monotonic() + 60
        job_id = await store.job_take(redis, timeout_s=2)
        if job_id:
            await process_one(svc, job_id)
    await redis.aclose()
    await sdk.close()


if __name__ == "__main__":
    asyncio.run(main())
