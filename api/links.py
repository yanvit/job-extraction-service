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


@lru_cache(maxsize=4096)
def _vacancy(doc_id: str) -> dict | None:
    try:
        row = _vacancies().get(doc_id, max_chars=0)
    except AccessDenied:
        return None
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
