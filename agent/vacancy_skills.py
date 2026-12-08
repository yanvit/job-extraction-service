"""Навички з вакансій знімка → data/corpus/vacancy_skills.jsonl (для підбору під резюме, agent/match.py).

    python -m agent.vacancy_skills             # лише ті вакансії, яких ще немає у файлі (платно, ~$0.0012 кожна)

Витягує екстрактор ДЗ1 (jobex, Haiku 5.5 + промпт v2): `skills` з позначкою required / nice to have. У файлі лише
назви навичок — без текстів вакансій. Живі вакансії (agent/vacancy_refresh.py) отримують навички тим самим
екстрактором під час оновлення, у `fields.skills`.

Навички йдуть в окрему таблицю бази (`vacancy_skills`), а не в колонки `vacancies`: вихід find_vacancies / get_vacancy
від цього не змінюється, і кеш LLM в evals лишається чинним.
"""
from __future__ import annotations

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKILLS = ROOT / "data" / "corpus" / "vacancy_skills.jsonl"


def load(path: Path = SKILLS) -> dict[str, list[dict]]:
    if not path.exists():
        return {}
    rows = [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]
    return {r["id"]: r["skills"] for r in rows}


def skills_of(posting: dict) -> list[dict]:
    """JobPosting (ДЗ1) → [{name, required}] без повторів."""
    out, seen = [], set()
    for s in posting.get("skills") or []:
        name = " ".join(str(s.get("name", "")).split())[:40]
        if name and name.lower() not in seen:
            seen.add(name.lower())
            out.append({"name": name, "required": bool(s.get("required"))})
    return out


def build(path: Path = SKILLS, concurrency: int = 4) -> None:
    import yaml
    from dotenv import load_dotenv
    from jobex.clients import Sampling, make_client
    from jobex.pipeline import Doc, extract_one
    from jobex.prompts import load_prompt

    from .vacancy_db import DB_PATH, VacancyStore
    load_dotenv(ROOT / ".env")
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    mcfg = next(m for m in cfg["models"] if m["id"] == "claude-haiku-5-5")
    client, prompt = make_client(mcfg, cfg["defaults"]), load_prompt("v2")
    done = load(path)
    store = VacancyStore(DB_PATH, groups=("public", "hr"))
    todo = [(r["id"], r["text"]) for r in store.con.execute("SELECT id, text FROM vacancies ORDER BY id")
            if r["id"] not in done]
    print(f"{len(done)} вже є, {len(todo)} витягти")

    def one(item):
        vid, text = item
        rec = extract_one(client, mcfg, prompt, Sampling("api_default"), Doc(vid, text[:9000]), "vacancy-skills")
        return vid, rec

    cost, failed = 0.0, []
    with ThreadPoolExecutor(concurrency) as pool, path.open("a", encoding="utf-8") as f:
        for vid, rec in pool.map(one, todo):
            cost += rec["cost_usd"]
            if rec["status"] not in ("ok", "repaired"):
                failed.append(vid)
                continue
            f.write(json.dumps({"id": vid, "skills": skills_of(rec["output"])}, ensure_ascii=False) + "\n")
    print(f"→ {path.relative_to(ROOT)}: +{len(todo) - len(failed)}, не вдалося {len(failed)} {failed[:5]}, ${cost:.4f}")


if __name__ == "__main__":
    if sys.argv[1:]:
        raise SystemExit(__doc__)
    build()
