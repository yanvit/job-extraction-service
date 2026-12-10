"""Дані клієнта на диску: видалення за вимогою («Видалити мої дані») і очищення покинутих файлів гостей.

Профіль CV, пам'ять агента й сповіщення лежать у `data/memory/<клієнт>.{json,cv.json,alerts.json}`. Клієнт — це
ім'я з API_KEYS або `guest-<hex>` з підписаної cookie; облікових записів немає, тож гість, який очистив cookie чи
змінив браузер, свого файлу вже не відкриє. Такі файли чистимо за віком (`guest.ttl_s` + запас), а API-клієнт
може видалити свої дані сам (`DELETE /v1/me/data`)."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import Path

log = logging.getLogger("api")
CLIENT_RE = re.compile(r"[\w-]{1,64}")                                   # те саме, що перевіряють сховища
GUEST_FILE = re.compile(r"^guest-[0-9a-f]{16}(?:\.cv|\.alerts)?\.json$")
KINDS = {"memory": ".json", "cv": ".cv.json", "alerts": ".alerts.json"}
GRACE_S = 3600                                                           # cookie живе ttl_s від видачі; файл — не довше


def erase_client(client: str, root: Path) -> dict[str, bool]:
    """Видаляє файли одного клієнта. Що саме було видалено — у відповіді; чужих файлів не торкається."""
    if not CLIENT_RE.fullmatch(client):
        raise ValueError("bad client id")
    out = {}
    for kind, suffix in KINDS.items():
        p = root / f"{client}{suffix}"
        out[kind] = p.exists()
        p.unlink(missing_ok=True)
    return out


async def erase_sessions(redis, client: str) -> int:
    """Історія розмов клієнта в Redis (session:<клієнт>:<id>)."""
    n = 0
    async for key in redis.scan_iter(match=f"session:{client}:*"):
        n += await redis.delete(key)
    return n


def purge_guests(root: Path, max_age_s: float, now: float | None = None) -> int:
    """Видаляє файли гостей, яких не змінювали довше за max_age_s. Лише імена `guest-<16 hex>…`: файли клієнтів
    з ключами й будь-що інше не чіпаємо."""
    now = time.time() if now is None else now
    n = 0
    if not root.is_dir():
        return 0
    for p in root.iterdir():
        if GUEST_FILE.match(p.name) and now - p.stat().st_mtime > max_age_s:
            p.unlink(missing_ok=True)
            n += 1
    return n


async def purge_loop(root: Path, guest_ttl_s: int, every_s: float = 3600) -> None:
    """Раз на годину: прибирає файли гостей, чия cookie давно сплила."""
    while True:
        try:
            n = await asyncio.to_thread(purge_guests, root, guest_ttl_s + GRACE_S)
            if n:
                log.info(json.dumps({"event": "guest_purge", "files": n}))
        except Exception as e:                       # noqa: BLE001 — збій прибирання не валить сервіс
            log.error(json.dumps({"event": "guest_purge_failed", "error": str(e)[:200]}))
        await asyncio.sleep(every_s)
