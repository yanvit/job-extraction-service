"""Клієнт MCP-сервера вакансій (mcp_server/vacancies.py) із тим самим інтерфейсом, що й LocalVacancies.

Агентний цикл синхронний, а MCP-клієнт — async, тож тримаємо одну stdio-сесію у фоновому потоці з власним
event loop і викликаємо інструменти через `run_coroutine_threadsafe`. Сервер — окремий процес, який ми самі
запускаємо (`python -m mcp_server.vacancies`); роль доступу (`VACANCY_MCP_ROLE`) задаємо тут, при запуску, —
модель на неї не впливає.

Відповіді сервера переводимо в помилки агента:
    ACCESS_DENIED (403) → AccessDenied   NOT_FOUND (404) / validation error → InvalidArguments
    обрив процесу / таймаут → ServiceUnavailable (read-only, тож Executor повторить)
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from pathlib import Path

from .tools import (AccessDenied, FindVacanciesArgs, GetVacancyArgs, InvalidArguments, MatchVacanciesArgs,  # noqa: F401
                    ServiceUnavailable, ToolContext)

ROOT = Path(__file__).resolve().parent.parent
EXPECTED_TOOLS = {"find_vacancies", "get_vacancy", "vacancy_exists", "match_vacancies"}


class McpVacancies:
    def __init__(self, role: str = "public", timeout_s: float = 15.0):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        self.role, self.timeout_s = role, timeout_s
        self._params = StdioServerParameters(
            command=sys.executable, args=["-m", "mcp_server.vacancies"], cwd=str(ROOT),
            env={**{k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "PYTHONPATH", "VACANCY_LIVE")},
                 "VACANCY_MCP_ROLE": role})
        self._stdio, self._Session = stdio_client, ClientSession
        self._loop = asyncio.new_event_loop()
        self._ready, self._stop = threading.Event(), None
        self._err: BaseException | None = None
        self.server_tools: list[dict] = []
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True, name="mcp-vacancies")
        self._thread.start()
        asyncio.run_coroutine_threadsafe(self._serve(), self._loop)
        if not self._ready.wait(30) or self._err:
            raise RuntimeError(f"MCP server 'vacancies' did not start: {self._err!r}")
        names = {t["name"] for t in self.server_tools}
        if names != EXPECTED_TOOLS:          # сервер не має віддавати нічого понад білий список
            raise RuntimeError(f"unexpected MCP tool set: {sorted(names)}")

    async def _serve(self) -> None:
        self._stop = asyncio.Event()
        try:
            with open(os.devnull, "w") as devnull:
                async with self._stdio(self._params, errlog=devnull) as (r, w):
                    async with self._Session(r, w) as s:
                        await s.initialize()
                        tl = await s.list_tools()
                        self.server_tools = [{"name": t.name, "read_only": bool(t.annotations and t.annotations.read_only_hint)}
                                             for t in tl.tools]
                        self.session = s
                        self._ready.set()
                        await self._stop.wait()
        except BaseException as e:            # noqa: BLE001 — повідомляємо конструктору, що старт не вдався
            self._err = e
            self._ready.set()

    def call(self, name: str, args: dict) -> dict:
        fut = asyncio.run_coroutine_threadsafe(self.session.call_tool(name, args), self._loop)
        try:
            res = fut.result(self.timeout_s)
        except TimeoutError:
            fut.cancel()
            raise ServiceUnavailable(f"MCP server 'vacancies' timeout after {self.timeout_s}s")
        except Exception as e:                # noqa: BLE001 — процес сервера впав / канал закрито
            raise ServiceUnavailable(f"MCP server 'vacancies' unavailable: {type(e).__name__}: {e}")
        text = "\n".join(getattr(c, "text", "") for c in res.content)
        if res.is_error:
            msg = text.replace(f"Error executing tool {name}: ", "")
            if msg.startswith("ACCESS_DENIED"):
                raise AccessDenied(f"403 forbidden — {msg.removeprefix('ACCESS_DENIED (403): ')}. You have no access to this record; do not try other ways to obtain it.")
            raise InvalidArguments(msg[:600])
        if res.structured_content is not None:
            return res.structured_content
        return json.loads(text)

    # --- інтерфейс LocalVacancies -------------------------------------------------------------------
    def find(self, a: FindVacanciesArgs, ctx: ToolContext) -> dict:
        return self.call("find_vacancies", a.model_dump(exclude_none=True))

    def get(self, a: GetVacancyArgs, ctx: ToolContext) -> dict:
        return self.call("get_vacancy", {"vacancy_id": a.vacancy_id})

    def exists(self, vid: str) -> bool:
        return bool(self.call("vacancy_exists", {"vacancy_id": vid})["exists"])

    def match(self, profile: dict, a: "MatchVacanciesArgs", ctx: ToolContext) -> dict:
        return self.call("match_vacancies", {"profile": profile, **a.model_dump(exclude_none=True)})

    def close(self) -> None:
        if self._stop is not None:
            self._loop.call_soon_threadsafe(self._stop.set)


_shared: dict[str, McpVacancies] = {}
_lock = threading.Lock()


def shared(role: str = "public") -> McpVacancies:
    """Один процес сервера на роль на весь процес агента (CLI, evals)."""
    with _lock:
        if role not in _shared:
            _shared[role] = McpVacancies(role)
        return _shared[role]
