"""Оновлення вакансій за розкладом: публічні job board API компаній → data/processed/live_vacancies.jsonl → SQLite.

    python -m agent.vacancy_refresh            # один прогін (платно лише за нові вакансії: ~$0.0012 кожна)
    VACANCY_LIVE=1 python -m api.worker        # те саме за розкладом (api/config.yaml → vacancy_refresh)

Що робить один прогін:
- завантажує кожен board з agent/ats.py → BOARDS і бере інженерні AI-ролі (ті самі фільтри, що й у знімку);
- **нова** вакансія або вакансія зі зміненим текстом → поля витягує екстрактор ДЗ1. Не більше `max_new` вакансій
  і `max_cost_usd` за прогін: решта чекає наступного прогону, тож перший прогін не з'їсть бюджет;
- **без змін** → лише `last_seen = сьогодні`, без виклику LLM;
- **зникла** з board'а, який завантажився успішно → `closed_at = сьогодні`. Запис лишається: на нього могли
  послатися раніше, а `find_vacancies` закритих уже не показує. З'явилась знову → `closed_at` знімається;
- board не завантажився (мережа, 5xx, не той JSON) або повернув 0 вакансій → його вакансії **не закриваються**:
  збій джерела — не привід «закрити» все. Такий board потрапляє у звіт як `failed`.

Djinni за розкладом не опитуємо: він уже блокував IP за часті запити (data/corpus/README.md). Його вакансії лишаються
знімком з `snapshot_at`, і їхню свіжість, як і раніше, оцінюємо за датою публікації.

Стан — у data/processed/live_vacancies.jsonl (не в git: тексти вакансій належать компаніям). Перший прогін бере
за основу job board-вакансії зі знімка (data/corpus/ai_vacancies.jsonl), щоб закрити ті, що вже зникли.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

from . import ats

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / "data" / "processed" / "live_vacancies.jsonl"
SNAPSHOT_AI = ROOT / "data" / "corpus" / "ai_vacancies.jsonl"
SNAPSHOT_DATE = "2026-12-07"            # коли зібрано ai_vacancies.jsonl (agent/vacancy_db.py → SNAPSHOTS)
BOARD_OF = {v: k for k, v in ats.SOURCES.items()}     # greenhouse → gh

log = logging.getLogger("agent.vacancy_refresh")
Fetch = Callable[[str, str], object]


@dataclass
class Report:
    date: str
    boards_ok: list[str] = field(default_factory=list)
    boards_failed: dict[str, str] = field(default_factory=dict)
    seen: int = 0
    new: int = 0
    updated: int = 0
    closed: int = 0
    reopened: int = 0
    deferred: int = 0                   # нові/змінені, на які не вистачило ліміту прогону — підуть наступного разу
    extract_failed: int = 0
    cost_usd: float = 0.0
    open_total: int = 0


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def board_key(rec: dict) -> str:
    """`gh:anthropic` для запису стану: з якого board'а вакансія (id має вигляд ats-<компанія>-<hex>)."""
    return f"{BOARD_OF.get(rec['source'], rec['source'])}:{rec['id'].split('-')[1]}"


def load_state(path: Path = STATE, seed: Path = SNAPSHOT_AI) -> dict[str, dict]:
    if path.exists():
        rows = [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]
        return {r["id"]: r for r in rows}
    state = {}
    if seed.exists():                   # перший прогін: job board-вакансії знімка, щоб закрити ті, що вже зникли
        for l in seed.read_text(encoding="utf-8").splitlines():
            r = json.loads(l) if l.strip() else None
            if r and r["id"].startswith("ats-"):
                state[r["id"]] = r | {"first_seen": SNAPSHOT_DATE, "last_seen": SNAPSHOT_DATE, "closed_at": None,
                                      "hash": digest(r["text"])}
    return state


def save_state(state: dict[str, dict], path: Path = STATE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".jsonl.tmp")
    rows = sorted(state.values(), key=lambda r: r["id"])
    tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    tmp.replace(path)                   # атомарно: читач ніколи не побачить половину файлу


def refresh(state: dict[str, dict], fetch: Fetch = ats.fetch_board, extract: ats.Extractor | None = None,
            today: str | None = None, max_new: int = 40, max_cost_usd: float = 0.10,
            boards: dict[str, list[str]] | None = None, known_skills: set[str] | None = None) -> Report:
    """Один прогін над `state` (змінюється на місці). `fetch` і `extract` підміняються в тестах.
    `known_skills` — id з навичками у знімку (data/corpus/vacancy_skills.jsonl): решті вакансій без `fields.skills`
    навички добираємо повторним витягуванням (у межах лімітів прогону), щоб їх можна було підбирати під резюме."""
    today = today or dt.date.today().isoformat()
    if known_skills is None:
        from .vacancy_skills import load as load_skills
        known_skills = set(load_skills())
    rep, budget_left, calls = Report(date=today), max_new, 0
    for src, companies in (boards or ats.BOARDS).items():
        for co in companies:
            key = f"{src}:{co}"
            try:
                rows = [r for r in ats.board_rows(src, co, fetch(src, co))]
            except Exception as e:      # noqa: BLE001 — збій одного board'а не зупиняє решту
                rep.boards_failed[key] = f"{type(e).__name__}: {e}"[:200]
                continue
            if not rows:                # порожня відповідь частіше означає збій API, ніж «закрили все»
                rep.boards_failed[key] = "empty board"
                continue
            rep.boards_ok.append(key)
            present = set()
            for r in filter(ats.is_engineering, rows):
                vid, text = ats.vacancy_id(r["co"], r["jid"]), ats.document(r)
                present.add(vid)
                rep.seen += 1
                old, h = state.get(vid), digest(text)
                has_skills = old is not None and ("skills" in (old.get("fields") or {}) or vid in known_skills)
                if old and old["hash"] == h and has_skills:
                    if old.get("closed_at"):
                        rep.reopened += 1
                    old.update(last_seen=today, closed_at=None, url=r["url"] or old.get("url"))
                    continue
                # стеля витрат з запасом на наступний виклик (середня ціна досі): прогін не перевищить max_cost_usd
                next_cost = rep.cost_usd / calls if calls else 0.0
                if budget_left <= 0 or rep.cost_usd + next_cost > max_cost_usd or extract is None:
                    rep.deferred += 1
                    if old:             # старі поля ще правдиві настільки, наскільки були: вакансія відкрита
                        old.update(last_seen=today, closed_at=None)
                    continue
                budget_left, calls = budget_left - 1, calls + 1
                fields, cost = extract(vid, text)
                rep.cost_usd += cost
                if fields is None:
                    rep.extract_failed += 1
                    continue
                rec = ats.record(r, text, fields)
                rec |= {"first_seen": old["first_seen"] if old else today, "last_seen": today, "closed_at": None,
                        "hash": h}
                state[vid] = rec
                rep.updated += bool(old)
                rep.new += not old
            for vid, rec in state.items():
                if board_key(rec) == key and vid not in present and not rec.get("closed_at"):
                    rec["closed_at"] = today
                    rep.closed += 1
    rep.cost_usd = round(rep.cost_usd, 4)
    rep.open_total = sum(not r.get("closed_at") for r in state.values())
    return rep


def run(max_new: int = 40, max_cost_usd: float = 0.10, state_path: Path = STATE, fetch: Fetch = ats.fetch_board,
        extract: ats.Extractor | None = None, rebuild: bool = True) -> Report:
    """Прогін зі збереженням стану й перебудовою бази вакансій (live). Повертає звіт для логу й Redis."""
    state = load_state(state_path)
    rep = refresh(state, fetch=fetch, extract=extract if extract is not None else ats.make_extractor(),
                  max_new=max_new, max_cost_usd=max_cost_usd)
    save_state(state, state_path)
    if rebuild:
        from .vacancy_db import LIVE_DB_PATH, build
        build(LIVE_DB_PATH, live_state=state_path)
    return rep


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    if sys.argv[1:]:
        raise SystemExit(__doc__)
    print(json.dumps(asdict(run()), ensure_ascii=False, indent=2))
