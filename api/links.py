"""Цитати → справжні посилання для клієнта: `[djinni-849503]` → https://djinni.co/jobs/849503-…

Агент і далі цитує id: на них тримається перевірка цитат у коді (agent/loop.py), і модель не пише URL, які могла б
вигадати. Посилання добирає сервер, і лише для id, що вже пройшли перевірку цитат:
- вакансія (`djinni-…`, `ats-…`, зокрема фрагмент `djinni-…#s002` з RAG-корпусу) → поле `url` у базі вакансій;
  читаємо лише групу public, тож посилань на чернетки HR немає навіть у теорії;
- документ корпусу (`law-diia-city#s004`) → `url` з data/sources/manifest.yaml (лише читання).
Посилання беруться лише з власних даних, і пропускаються лише http(s): нічого з тексту моделі в href не потрапляє.
"""
from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

import yaml

from agent.vacancy_db import VACANCY_ID_RE, AccessDenied, VacancyStore

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "data" / "sources" / "manifest.yaml"
_VACANCY = re.compile(VACANCY_ID_RE)


@lru_cache(maxsize=1)
def _documents() -> dict[str, dict]:
    docs = yaml.safe_load(MANIFEST.read_text(encoding="utf-8")).get("documents", [])
    return {d["id"]: {"url": d.get("url"), "title": d.get("title")} for d in docs}


@lru_cache(maxsize=1)
def _vacancies() -> VacancyStore:
    return VacancyStore(groups=("public",))


CARD_FIELDS = ("title", "company", "url", "salary_min", "salary_max", "work_format", "english", "seniority",
               "published", "snapshot_at", "source", "closed_at", "verified_open_at")


def _version() -> float | None:
    """mtime бази: у живому режимі worker її перебудовує, і кеш карток має це бачити (версія — частина ключа)."""
    store = _vacancies()
    store.con                                   # перепідключення, якщо файл бази змінився
    return store.version


def _row(doc_id: str) -> dict | None:
    return _row_at(doc_id, _version())


@lru_cache(maxsize=4096)
def _row_at(doc_id: str, version: float | None) -> dict | None:
    try:
        return _vacancies().get(doc_id, max_chars=0)
    except AccessDenied:
        return None


def vacancies(citations: list[str]) -> list[dict]:
    """Картки процитованих вакансій для UI: назва, компанія, вилка, формат, англійська, дати, посилання. Лише з
    групи public і лише для id, що пройшли перевірку цитат; порядок — як у відповіді, без повторів."""
    out, seen = [], set()
    for cid in citations:
        doc_id = cid.split("#", 1)[0]
        if doc_id in seen or not _VACANCY.match(doc_id):
            continue
        seen.add(doc_id)
        row = _row(doc_id)
        if row:
            card = {"id": doc_id, **{k: row.get(k) for k in CARD_FIELDS}}
            if not str(card.get("url") or "").startswith(("https://", "http://")):
                card["url"] = None
            out.append(card)
    return out


def _vacancy(doc_id: str) -> dict | None:
    row = _row(doc_id)
    if not row or not row.get("url"):
        return None
    return {"url": row["url"], "title": " · ".join(x for x in (row.get("title"), row.get("company")) if x)}


def resolve(citations: list[str]) -> dict[str, dict]:
    """{id цитати: {url, title}} для тих id, які вдалося знайти. Невідомі id просто пропускаються."""
    out: dict[str, dict] = {}
    for cid in citations:
        doc_id = cid.split("#", 1)[0]
        link = _vacancy(doc_id) if _VACANCY.match(doc_id) else _documents().get(doc_id)
        if link and str(link.get("url", "")).startswith(("https://", "http://")):
            out[cid] = link
    return out
