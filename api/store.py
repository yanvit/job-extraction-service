"""Усе, що API тримає в Redis: кеш відповідей, rate limit, добовий бюджет, історія розмов, відкладені дії, черга задач.

Ключі:
    cache:<sha>                     відповідь (JSON), TTL cache.ttl_s
    rl:<client>:<хвилина>           лічильник запитів, TTL 60 с
    budget:<client>:<YYYY-MM-DD>    витрачено $ за добу UTC, TTL 2 доби
    session:<client>:<session_id>   історія повідомлень (JSON), TTL session.ttl_s
    action:<id>                     дія, що чекає підтвердження (JSON), TTL pending_actions.ttl_s
    job:<id>                        статус і результати фонової задачі (JSON), TTL jobs.ttl_s
    jobs:queue / jobs:processing    черга задач і задачі, які worker узяв у роботу
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import datetime, timedelta, timezone

QUEUE, PROCESSING = "jobs:queue", "jobs:processing"


# ------------------------------------------------------------------ кеш відповідей ------------------------------------
def normalize(question: str) -> str:
    """Регістр, пробіли й кінцева пунктуація не змінюють відповідь — нормалізуємо, щоб кеш їх не розрізняв."""
    return re.sub(r"\s+", " ", question).strip().strip("?!.… ").lower()


def cache_key(question: str, *, model: str, prompt: str, index: str, tools: list[str]) -> str:
    """Ключ містить усе, від чого залежить відповідь: запит, модель, версію промпту (і описів інструментів),
    версію індексу (корпус і чанки) і набір інструментів. Зміна будь-чого → інший ключ, старі відповіді не віддаються."""
    blob = json.dumps({"q": normalize(question), "model": model, "prompt": prompt, "index": index,
                       "tools": sorted(tools)}, ensure_ascii=False, sort_keys=True)
    return "cache:" + hashlib.sha256(blob.encode()).hexdigest()[:40]


async def cache_get(r, key: str) -> dict | None:
    raw = await r.get(key)
    return json.loads(raw) if raw else None


async def cache_put(r, key: str, value: dict, ttl_s: int) -> None:
    await r.set(key, json.dumps(value, ensure_ascii=False), ex=ttl_s)


# ------------------------------------------------------------------ rate limit і бюджет -------------------------------
async def hit_rate_limit(r, client: str, limit: int, now: float | None = None) -> tuple[bool, int, int]:
    """Фіксоване вікно в 60 с. INCR і EXPIRE — в одній транзакції (MULTI/EXEC): ключ не лишиться без TTL,
    навіть якщо процес упаде між командами. Повертає (дозволено, скільки вже запитів, секунд до нового вікна)."""
    now = time.time() if now is None else now
    window = int(now // 60)
    key = f"rl:{client}:{window}"
    async with r.pipeline(transaction=True) as p:
        p.incr(key)
        p.expire(key, 60)
        count, _ = await p.execute()
    retry_after = max(1, 60 - int(now % 60))
    return count <= limit, count, retry_after


def _day(now: float) -> tuple[str, int]:
    d = datetime.fromtimestamp(now, tz=timezone.utc)
    midnight = (d + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return d.strftime("%Y-%m-%d"), max(1, int((midnight - d).total_seconds()))


async def budget_spent(r, client: str, now: float | None = None) -> tuple[float, int]:
    """(витрачено $ сьогодні, секунд до опівночі UTC)."""
    day, left = _day(time.time() if now is None else now)
    raw = await r.get(f"budget:{client}:{day}")
    return float(raw or 0), left


async def budget_add(r, client: str, usd: float, now: float | None = None) -> float:
    if usd <= 0:
        return (await budget_spent(r, client, now))[0]
    day, _ = _day(time.time() if now is None else now)
    key = f"budget:{client}:{day}"
    async with r.pipeline(transaction=True) as p:
        p.incrbyfloat(key, usd)
        p.expire(key, 2 * 86400)
        total, _ = await p.execute()
    return float(total)


# ------------------------------------------------------------------ історія розмови -----------------------------------
def trim_history(messages: list[dict], max_messages: int) -> list[dict]:
    """Останні max_messages повідомлень, але починаючи з репліки користувача текстом: не можна обрізати посередині
    пари tool_use → tool_result, інакше API моделі відхилить історію."""
    tail = messages[-max_messages:]
    for i, m in enumerate(tail):
        if m["role"] == "user" and isinstance(m["content"], str):
            return tail[i:]
    return []


async def session_load(r, client: str, sid: str) -> list[dict]:
    raw = await r.get(f"session:{client}:{sid}")
    return json.loads(raw) if raw else []


async def session_save(r, client: str, sid: str, messages: list[dict], max_messages: int, ttl_s: int) -> None:
    await r.set(f"session:{client}:{sid}", json.dumps(trim_history(messages, max_messages), ensure_ascii=False),
                ex=ttl_s)


# ------------------------------------------------------------------ відкладені дії ------------------------------------
async def action_put(r, action_id: str, value: dict, ttl_s: int) -> None:
    await r.set(f"action:{action_id}", json.dumps(value, ensure_ascii=False), ex=ttl_s)


async def action_take(r, action_id: str) -> dict | None:
    """GETDEL: підтвердити одну дію можна лише раз, навіть якщо клієнт надішле confirm двічі одночасно."""
    raw = await r.getdel(f"action:{action_id}")
    return json.loads(raw) if raw else None


# ------------------------------------------------------------------ фонові задачі -------------------------------------
async def job_put(r, job: dict, ttl_s: int) -> None:
    job["updated_at"] = time.time()
    await r.set(f"job:{job['job_id']}", json.dumps(job, ensure_ascii=False), ex=ttl_s)


async def job_get(r, job_id: str) -> dict | None:
    raw = await r.get(f"job:{job_id}")
    return json.loads(raw) if raw else None


async def job_enqueue(r, job: dict, ttl_s: int) -> None:
    await job_put(r, job, ttl_s)
    await r.lpush(QUEUE, job["job_id"])


async def job_take(r, timeout_s: float = 5) -> str | None:
    """BLMOVE queue → processing: задача не губиться, якщо worker упаде посеред роботи (див. recover)."""
    return await r.blmove(QUEUE, PROCESSING, timeout_s, "RIGHT", "LEFT")


async def job_finish(r, job_id: str) -> None:
    await r.lrem(PROCESSING, 0, job_id)


async def job_recover(r) -> int:
    """При старті worker'а: усе, що лишилось у processing після падіння, повертаємо в чергу."""
    n = 0
    while await r.lmove(PROCESSING, QUEUE, "LEFT", "RIGHT"):
        n += 1
    return n
