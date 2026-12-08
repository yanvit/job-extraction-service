"""Підбір вакансій під резюме: детермінована оцінка 0–100 з поясненням, без LLM.

Оцінка — сума складових; складова, про яку вакансія нічого не каже, рахується нейтрально (не карає й не дає повний бал):
| складова | вага | як рахуємо |
|---|---|---|
| навички | 50 | частка обов'язкових навичок вакансії, які є в резюме (до 45, з поправкою на кількість — див. нижче) + до 5 за «буде плюсом». Немає обов'язкових — частка «буде плюсом» від 50. Немає навичок зовсім — 20 |
| роль | 15 | стек вакансії серед ролей резюме → 15; стек є серед навичок (Python, Java…) → 10 |
| рівень | 15 | збіг → 15; кандидат на рівень вище → 10; на рівень нижче → 5; не вказано в одного з двох → 8 |
| досвід | 10 | років не менше, ніж треба → 10; бракує до року → 5; більше → 0 і **перешкода** |
| англійська | 10 | рівень не нижчий за вимогу → 10; нижчий → 0 і **перешкода**; невідомо → 5 |

Кожна **перешкода** знімає ще 10 балів: вакансія з англійською C2 для кандидата з B2 не має бути першою в списку,
але й не зникає — людина може податися й так, тож бачить і бал, і причину.

**Мало обов'язкових навичок — слабкий доказ.** Вакансія з однією обов'язковою навичкою («Go»), яка є в резюме, давала
повні 45 балів — так само, як вакансія, де збіглися всі десять. Тому частка збігу змішується з нейтральним балом
(`SKILL_NEUTRAL`, той самий, що для вакансії без навичок) з вагою n/(n+1): одна навичка — навпіл, чотири — 80% від
частки, десять — 91%. Повний збіг за довгим списком майже не втрачає, а збіг «1 з 1» більше не обганяє справжніх збігів.

**Свіжість.** Вакансія знімка без `verified_open_at`, опублікована більш ніж за `STALE_DAYS` днів до `snapshot_at`,
найімовірніше вже закрита (те саме правило, що в промпті агента). Вона втрачає `STALE_PENALTY` балів (понад
`VERY_STALE_DAYS` — `VERY_STALE_PENALTY`) і отримує примітку з причиною. Вакансію, яку бачили відкритою на job board'і
(`verified_open_at`), не штрафуємо, хоч би коли її опублікували: давня дата публікації там не ознака закриття.

Формат роботи (якщо кандидат указав бажаний) не входить у бал: без збігу — примітка, а фільтром він стає, лише якщо
його передали аргументом.

Навички порівнюються за нормалізованими ключами з метрик ДЗ1 (jobex.evaluate.skill_keys): «Postgres» = «PostgreSQL»,
«k8s» = «Kubernetes», «Node.js» = «NodeJS». Деякі навички мають на увазі інші (`IMPLIES`): хто пише на Django, знає
Python; хто працює з PostgreSQL, знає SQL. Без цього «бракує SQL» стояло б біля резюме з PostgreSQL.
"""
from __future__ import annotations

from datetime import date

from jobex.evaluate import skill_keys

from .cv import CVProfile

LEVELS = ("trainee", "junior", "middle", "senior", "lead")
ENGLISH = ("A1", "A2", "B1", "B2", "C1", "C2")
WEIGHTS = {"skills": 50, "role": 15, "seniority": 15, "experience": 10, "english": 10}
BLOCKER_PENALTY = 10
SKILL_NEUTRAL = 20                 # бал за навички, коли доказів немає (у вакансії не виділено навичок)
STALE_DAYS, STALE_PENALTY = 30, 10
VERY_STALE_DAYS, VERY_STALE_PENALTY = 90, 20
_SQL = ("postgresql", "mysql", "mssql", "sqlserver", "mariadb", "oracle", "sqlite", "clickhouse", "bigquery",
        "snowflake", "redshift")
IMPLIES = {**{k: {"sql"} for k in _SQL},
           **{k: {"python"} for k in ("django", "flask", "fastapi", "pandas", "pytorch", "celery")},
           **{k: {"javascript"} for k in ("typescript", "react", "vue", "angular", "node", "nextjs")},
           "spring": {"java"}, "springboot": {"java"}, "laravel": {"php"}, "symfony": {"php"}, "rails": {"ruby"},
           "rubyonrails": {"ruby"}, "aspnet": {"c#"}, "aspnetcore": {"c#"}}


def cv_keys(profile: CVProfile) -> set[str]:
    keys = set().union(*(skill_keys(s) for s in profile.skills)) if profile.skills else set()
    return keys.union(*(IMPLIES.get(k, set()) for k in keys)) if keys else keys


def score(profile: CVProfile, vac: dict, vskills: list[dict], keys: set[str] | None = None) -> dict:
    """Одна вакансія → {score, parts, matched_required, missing_required, matched_nice, blockers, notes}."""
    keys = cv_keys(profile) if keys is None else keys
    parts, blockers, notes = {}, [], []
    req = [s for s in vskills if s["required"]]
    nice = [s for s in vskills if not s["required"]]
    # навичка вакансії може дати кілька ключів (рядок на ключ) — групуємо за назвою
    def names(group, hit: bool) -> list[str]:
        by_name: dict[str, set] = {}
        for s in group:
            by_name.setdefault(s["name"], set()).add(s["key"])
        return [n for n, ks in by_name.items() if bool(ks & keys) == hit]
    matched_req, missing_req = names(req, True), names(req, False)
    matched_nice = names(nice, True)
    n_req = len(matched_req) + len(missing_req)
    if n_req:
        w = n_req / (n_req + 1)                  # скільки довіряти частці: «1 з 1» — слабкий доказ
        parts["skills"] = round(w * 45 * len(matched_req) / n_req + (1 - w) * SKILL_NEUTRAL + min(5, 2 * len(matched_nice)))
    elif nice:                    # лише «буде плюсом»: інших сигналів про стек немає, тож вони й є мірою збігу
        parts["skills"] = round(50 * len(matched_nice) / len(names(nice, True) + names(nice, False)))
    else:
        parts["skills"] = SKILL_NEUTRAL
        notes.append("у вакансії не виділено навичок — оцінка за навички нейтральна")

    stack = (vac.get("stack") or "").lower()
    if stack in {r.lower() for r in profile.roles}:
        parts["role"] = 15
    elif stack and skill_keys(stack) & keys:
        parts["role"] = 10
    else:
        parts["role"] = 0

    vs, cs = vac.get("seniority"), profile.seniority
    if not vs or not cs:
        parts["seniority"] = 8
    else:
        d = LEVELS.index(cs) - LEVELS.index(vs)
        parts["seniority"] = {0: 15, 1: 10, -1: 5}.get(d, 0)
        if d <= -2:
            blockers.append(f"рівень вакансії {vs}, у резюме {cs}")
        elif d >= 2:
            notes.append(f"рівень вакансії ({vs}) нижчий за ваш ({cs})")

    need, have = vac.get("experience_years"), profile.experience_years
    if need is None:
        parts["experience"] = 7
    elif have is None:
        parts["experience"] = 5
    elif have >= need:
        parts["experience"] = 10
    elif need - have <= 1:
        parts["experience"] = 5
    else:
        parts["experience"] = 0
        blockers.append(f"потрібно {need:g}+ років досвіду, у резюме {have:g}")

    ve, ce = vac.get("english"), profile.english
    if not ve:
        parts["english"] = 10
    elif not ce:
        parts["english"] = 5
        notes.append(f"вакансія вимагає англійську {ve}, у резюме рівень не вказано")
    elif ENGLISH.index(ce) >= ENGLISH.index(ve):
        parts["english"] = 10
    else:
        parts["english"] = 0
        blockers.append(f"потрібна англійська {ve}, у резюме {ce}")

    fmt = set((vac.get("work_format") or "").split(",")) - {""}
    if profile.work_format and fmt and not fmt & set(profile.work_format):
        notes.append(f"формат вакансії: {', '.join(sorted(fmt))}; ви шукаєте: {', '.join(profile.work_format)}")

    stale = stale_penalty(vac)
    if stale:
        notes.append(f"опублікована {vac['published']}, за {age_days(vac)} днів до знімка ({vac['snapshot_at']}): "
                     f"ймовірно вже закрита, −{stale} балів")

    total = sum(parts.values()) - BLOCKER_PENALTY * len(blockers) - stale
    return {"score": max(0, total), "parts": parts, "matched_required": matched_req,
            "missing_required": missing_req, "matched_nice": matched_nice, "blockers": blockers, "notes": notes}


def age_days(vac: dict) -> int | None:
    """Скільки днів між публікацією і знімком; None, якщо однієї з дат немає."""
    try:
        return (date.fromisoformat(vac["snapshot_at"]) - date.fromisoformat(vac["published"])).days
    except (KeyError, TypeError, ValueError):
        return None


def stale_penalty(vac: dict) -> int:
    if vac.get("verified_open_at"):
        return 0
    age = age_days(vac)
    if age is None or age <= STALE_DAYS:
        return 0
    return VERY_STALE_PENALTY if age > VERY_STALE_DAYS else STALE_PENALTY


CARD = ("id", "title", "company", "stack", "seniority", "experience_years", "work_format", "english", "cities",
        "salary_min", "salary_max", "published", "snapshot_at", "verified_open_at")


def match(store, profile: CVProfile, stack: str | None = None, work_format: str | None = None,
          limit: int = 5, vacancy_id: str | None = None) -> dict:
    """Усі відкриті вакансії (з фільтрами) → оцінка кожної → найкращі `limit`. `store` — agent.vacancy_db.VacancyStore.

    З `vacancy_id` — оцінка однієї вакансії і її місце (`rank`) серед усіх відкритих (фільтри тоді не діють): «чи
    підходить мені X» не залежить від того, чи X потрапила в найкращі N. Немає такої або закрита → LookupError;
    чужа група доступу → AccessDenied бази (як у get_vacancy)."""
    if vacancy_id:
        row = store.get(vacancy_id, max_chars=0)
        if row is None:
            raise LookupError(f"vacancy {vacancy_id} does not exist")
        if row.get("closed_at"):
            raise LookupError(f"vacancy {vacancy_id} was closed on {row['closed_at']}; only open vacancies are scored")
        stack = work_format = None
    vacs = store.open_vacancies(stack=stack, work_format=work_format)
    skills = store.skills([v["id"] for v in vacs])
    keys = cv_keys(profile)
    scored = []
    for v in vacs:
        s = score(profile, v, skills.get(v["id"], []), keys)
        scored.append({**{k: v[k] for k in CARD if k in v}, **s})
    # рівний бал — новіша вакансія вище: старі найімовірніше вже закриті
    scored.sort(key=lambda x: (-x["score"], -(int((x.get("published") or "0000-00-00").replace("-", "")))))
    if vacancy_id:
        rank = next(i for i, m in enumerate(scored, 1) if m["id"] == vacancy_id)
        return {"scored": len(scored), "returned": 1, "matches": [scored[rank - 1]], "rank": rank}
    return {"scored": len(scored), "returned": min(limit, len(scored)), "matches": scored[:limit]}
