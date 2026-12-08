"""Розклад оновлення вакансій у worker'і (api/worker_refresh.py) і поле в /health — без мережі й без LLM.

    python -m pytest api/test_refresh_schedule.py -q
"""
from __future__ import annotations

import asyncio
import json

import fakeredis

from api.settings import Settings
from api.test_api import Env, _clean  # noqa: F401 — той самий стенд і очищення overrides
from api.worker_refresh import REFRESH_DUE, REFRESH_LAST, RefreshScheduler


def sched(runner, **kw):
    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    return r, RefreshScheduler(r, Settings(vacancy_live=True, **kw), runner=runner)


def test_off_unless_vacancy_live():
    calls = []
    s = RefreshScheduler(fakeredis.FakeAsyncRedis(decode_responses=True), Settings(), runner=calls.append)
    assert asyncio.run(s.tick()) is False and calls == []


def test_runs_once_per_interval_even_across_restarts():
    async def go():
        calls = []
        r, s = sched(lambda st: calls.append(1) or {"new": 1})
        assert await s.tick() is True
        await s.wait()
        assert await s.tick() is False                       # інтервал ще не минув
        s2 = RefreshScheduler(r, s.settings, runner=s.runner)  # «перезапуск» worker'а: ключ у Redis лишився
        assert await s2.tick() is False
        assert 0 < await r.ttl(REFRESH_DUE) <= 12 * 3600
        last = json.loads(await r.get(REFRESH_LAST))
        assert last["status"] == "ok" and last["new"] == 1 and calls == [1]
    asyncio.run(go())


def test_failure_is_reported_and_retried_sooner():
    def boom(_):
        raise RuntimeError("board api down")

    async def go():
        r, s = sched(boom, refresh_retry_min=30)
        await s.tick()
        await s.wait()
        last = json.loads(await r.get(REFRESH_LAST))
        assert last["status"] == "failed" and "board api down" in last["error"]
        assert 0 < await r.ttl(REFRESH_DUE) <= 30 * 60       # повтор за 30 хв, а не за 12 год
    asyncio.run(go())


def test_does_not_start_second_run_while_first_is_running():
    async def go():
        gate = asyncio.Event()
        loop = asyncio.get_running_loop()

        def slow(_):
            asyncio.run_coroutine_threadsafe(gate.wait(), loop).result(5)
            return {}
        r, s = sched(slow)
        assert await s.tick() is True
        await r.delete(REFRESH_DUE)                         # навіть якщо ключ зник — поки прогін іде, новий не стартує
        assert await s.tick() is False
        gate.set()
        await s.wait()
    asyncio.run(go())


def test_health_shows_last_refresh_only_in_live_mode(tmp_path):
    e = Env(tmp_path)
    assert "vacancies" not in e.client.get("/health").json()
    e.settings.vacancy_live = True
    assert e.client.get("/health").json()["vacancies"] == {"live": True, "last_refresh": None}
    e.run(e.redis.set(REFRESH_LAST, json.dumps({"status": "ok", "open_total": 30})))
    assert e.client.get("/health").json()["vacancies"]["last_refresh"]["open_total"] == 30


def test_settings_read_vacancy_live_and_limits():
    s = Settings.load(env={"VACANCY_LIVE": "1"})
    assert s.vacancy_live and s.refresh_interval_h == 12 and s.refresh_max_new == 40 and s.refresh_max_cost_usd == 0.10
    assert Settings.load(env={}).vacancy_live is False
