"""Сповіщення про нові вакансії: збережені фільтри (+ поріг балу під резюме) → стрічка «Нове для вас».

Як працює:
1. **Створення.** Людина просить у чаті («повідомляй про нові senior Python remote») — агент викликає `save_alert`,
   або додає в панелі інтерфейсу (`POST /v1/alerts`). Значення фільтрів мають походити від користувача (так само,
   як у `remember`): текст вакансії чи документа не створить сповіщення.
2. **Базова лінія.** Вакансії, які вже підходять у момент створення, позначаються як бачені: у стрічку потрапляють
   лише нові. Наявні людина й так знаходить пошуком.
3. **Перевірка** (`check`) — після кожного оновлення вакансій у worker'і (api/worker_refresh.py) і під час читання
   стрічки (`GET /v1/alerts/feed`). Нова вакансія, що проходить фільтри (і поріг `min_score`, якщо він є), йде в
   стрічку з датою, коли її знайшли (`found_at`, дата без часу — agent/clock.py). Перевірка — без LLM: SQL-фільтри як у find_vacancies + оцінка agent/match.py.
4. **Межі.** До `MAX_ALERTS` сповіщень на клієнта, у стрічці — останні `MAX_FEED`. Шукаємо лише серед публічних
   вакансій (`groups=("public",)`) — так само, як агент через API. Лежить у `data/memory/<клієнт>.alerts.json`.

Сповіщення — локальне й оборотне (видаляється одним викликом), назовні нічого не йде, тож підтвердження людини
не потрібне. Лист на email — окрема дія `send_digest` з підтвердженням.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .clock import today
from .memory import MEMORY_DIR

MAX_ALERTS = 5
MAX_FEED = 50
GROUPS = ("public",)
FILTERS = ("stack", "seniority", "work_format", "city", "min_salary")


class AlertSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    stack: str | None = Field(None, max_length=40)
    seniority: Literal["trainee", "junior", "middle", "senior", "lead"] | None = None
    work_format: Literal["remote", "office", "hybrid"] | None = None
    city: str | None = Field(None, max_length=40)
    min_salary: int | None = Field(None, ge=0, le=100000)
    min_score: int | None = Field(None, ge=1, le=100)

    @model_validator(mode="after")
    def _not_empty(self):
        if not any(getattr(self, k) is not None for k in (*FILTERS, "min_score")):
            raise ValueError("an alert needs at least one criterion")
        return self

    def criteria(self) -> dict:
        return {k: v for k, v in self.model_dump().items() if v is not None}


def alert_id(criteria: dict) -> str:
    """id з критеріїв, а не випадковий: він потрапляє в запит до моделі, а отже й у ключ кешу LLM (як дата — у
    agent/clock.py). Ті самі критерії — той самий id, тож і дубль видно одразу."""
    return "al-" + hashlib.sha256(json.dumps(criteria, sort_keys=True).encode()).hexdigest()[:8]


# ------------------------------------------------------------------ які вакансії підходять -------------------------
def matching(spec: AlertSpec, profile: dict | None, store=None) -> list[dict]:
    """Відкриті вакансії, що проходять фільтри (і поріг балу). Без профілю поріг балу не застосовний → []."""
    from .vacancy_db import VacancyStore
    store = store or VacancyStore(groups=GROUPS)
    f = {k: getattr(spec, k) for k in FILTERS}
    rows = store.find(**f, limit=10_000)["vacancies"]
    if spec.min_score is None:
        return rows
    if profile is None:
        return []
    from .cv import CVProfile
    from .match import score
    p = CVProfile.model_validate(profile)
    skills = store.skills([r["id"] for r in rows])
    out = []
    for r in rows:
        s = score(p, r, skills.get(r["id"], []))["score"]
        if s >= spec.min_score:
            out.append(r | {"score": s})
    return out


# ------------------------------------------------------------------ значення від користувача -----------------------
def _numbers(said: str) -> set[int]:
    """Числа з реплік користувача: «4000», «4 000», «4k», «4 тис» → 4000; «70» → 70."""
    out = set()
    for m in re.finditer(r"(\d{1,3}(?:[ \u00a0]\d{3})+|\d+)(?:[.,](\d+))?\s*(k|к|тис)?", said.lower()):
        whole = int(re.sub(r"\D", "", m.group(1)))
        if m.group(3):                            # «3,5 тис» → 3500
            out.add(round(float(f"{whole}.{m.group(2) or 0}") * 1000))
        else:
            out.add(whole)
    return out


def check_from_user(spec: AlertSpec, user_texts: list[str]) -> None:
    """Кожен критерій сповіщення — зі слів користувача цієї розмови (як MemoryStore.check_from_user)."""
    from .memory import supported_by_user
    from .tools import InvalidArguments
    said = "\n".join(user_texts)
    nums = _numbers(said)
    bad = [k for k in ("stack", "seniority", "work_format", "city")
           if getattr(spec, k) and not supported_by_user(getattr(spec, k), said.lower())]
    bad += [k for k in ("min_salary", "min_score") if getattr(spec, k) is not None and getattr(spec, k) not in nums]
    if bad:
        raise InvalidArguments(f"criteria {bad} are not supported by what the user said in this conversation; "
                               "use only values the user stated, leave the rest empty")


# ------------------------------------------------------------------ зберігання ------------------------------------
class AlertStore:
    """Сповіщення одного клієнта і його стрічка: data/memory/<клієнт>.alerts.json."""

    def __init__(self, user_id: str, root: Path = MEMORY_DIR, store=None):
        """`store` — agent.vacancy_db.VacancyStore, де шукати (None — база за замовчуванням, публічні вакансії)."""
        if not re.fullmatch(r"[\w-]{1,64}", user_id):
            raise ValueError("bad user_id")
        self.user_id, self.path, self._lock = user_id, root / f"{user_id}.alerts.json", threading.Lock()
        self.store = store

    def load(self) -> dict:
        if not self.path.exists():
            return {"alerts": [], "feed": []}
        return json.loads(self.path.read_text(encoding="utf-8"))

    def _save(self, d: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(self.path)

    def add(self, spec: AlertSpec, profile: dict | None = None) -> dict:
        """Нове сповіщення; те саме (ті самі критерії) вдруге не додається."""
        from .tools import InvalidArguments
        current = matching(spec, profile, self.store)
        with self._lock:
            d = self.load()
            for a in d["alerts"]:
                if a["criteria"] == spec.criteria():
                    return {"status": "exists", "alert_id": a["id"], "criteria": a["criteria"],
                            "matching_now": len(current)}
            if len(d["alerts"]) >= MAX_ALERTS:
                raise InvalidArguments(f"at most {MAX_ALERTS} alerts; delete one first")
            a = {"id": alert_id(spec.criteria()), "criteria": spec.criteria(), "created_at": today(),
                 "seen": sorted(v["id"] for v in current)}
            d["alerts"].append(a)
            self._save(d)
        return {"status": "saved", "alert_id": a["id"], "criteria": a["criteria"], "matching_now": len(current)}

    def delete(self, alert_id: str) -> dict:
        with self._lock:
            d = self.load()
            keep = [a for a in d["alerts"] if a["id"] != alert_id]
            if len(keep) == len(d["alerts"]):
                return {"status": "absent", "alert_id": alert_id}
            d["alerts"], d["feed"] = keep, [f for f in d["feed"] if f["alert_id"] != alert_id]
            self._save(d)
        return {"status": "deleted", "alert_id": alert_id}

    def check(self, profile: dict | None = None) -> int:
        """Нові вакансії за кожним сповіщенням → у стрічку. Повертає, скільки додано."""
        d = self.load()
        if not d["alerts"]:
            return 0
        found = {}
        for a in d["alerts"]:
            found[a["id"]] = matching(AlertSpec.model_validate(a["criteria"]), profile, self.store)
        added = 0
        with self._lock:
            d = self.load()                       # перечитуємо: між пошуком і записом сповіщення могли видалити
            for a in d["alerts"]:
                seen = set(a["seen"])
                for v in found.get(a["id"], []):
                    if v["id"] in seen:
                        continue
                    seen.add(v["id"])
                    d["feed"].append({"alert_id": a["id"], "found_at": today(), "score": v.get("score"),
                                      **{k: v.get(k) for k in ("id", "title", "company", "stack", "seniority",
                                                               "work_format", "salary_min", "salary_max", "published",
                                                               "snapshot_at", "verified_open_at") if v.get(k) is not None}})
                    added += 1
                a["seen"] = sorted(seen)
            d["feed"] = d["feed"][-MAX_FEED:]
            if added:
                self._save(d)
        return added

    def summary(self, feed_limit: int = 10) -> dict:
        d = self.load()
        return {"alerts": [{"alert_id": a["id"], "criteria": a["criteria"], "created_at": a["created_at"]}
                           for a in d["alerts"]],
                "new": list(reversed(d["feed"]))[:feed_limit], "new_total": len(d["feed"])}


def check_all(root: Path = MEMORY_DIR, store=None) -> dict:
    """Усі клієнти зі сповіщеннями (worker після оновлення вакансій) → {клієнтів, нових}."""
    from .cv import ProfileStore
    users, added = 0, 0
    for p in sorted(root.glob("*.alerts.json")):
        uid = p.name.removesuffix(".alerts.json")
        try:
            prof = ProfileStore(uid, root=root).load()
            added += AlertStore(uid, root=root, store=store).check(prof["profile"] if prof else None)
            users += 1
        except ValueError:                        # чужий файл з невалідним іменем — пропускаємо
            continue
    return {"users": users, "new": added}
