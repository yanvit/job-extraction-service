#!/usr/bin/env python3
"""Добір AI-вакансій (AI Engineer, Forward Deployed Engineer, ML Engineer) → data/corpus/ai_vacancies.jsonl.

Два джерела, обидва публічні:
- **Djinni** — сторінки вакансій, збережені як HTML (по одній на файл, `<id>.html` + `<id>.url`). Завантажувати з
  паузами ≥ 10 с: Djinni уже блокував IP за часті запити (data/corpus/README.md). Поля потім витягує той самий
  regex-парсер сайдбару, що й для 150 вакансій ДЗ2 (agent/vacancy_db.py → parse), тож тут лише текст.
- **Публічні job board API компаній** (Greenhouse, Ashby, Lever) — JSON, призначений для показу вакансій назовні,
  без авторизації. Сайдбару Djinni там немає, тому поля витягує **екстрактор з ДЗ1** (jobex, Haiku 5.5 + промпт v2):
  рівень лише з явного маркера, зарплата з періодом, мови. Річні вилки переводимо в USD на місяць.

    python scripts/build_ai_vacancies.py fetch-ats  DIR          # JSON job board'ів → DIR/<src>_<company>.json
    python scripts/build_ai_vacancies.py build DJINNI_DIR ATS_DIR # → data/corpus/ai_vacancies.jsonl (платно, ~$0.03)

Ці вакансії йдуть лише в базу вакансій (SQLite → MCP), а НЕ в RAG-індекс ДЗ2: зміна чанків інвалідувала б кеш evals.
"""
from __future__ import annotations

import datetime as dt
import glob
import hashlib
import html
import json
import os
import re
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))           # jobex (ДЗ1) — пакет у корені репозиторію
OUT = ROOT / "data" / "corpus" / "ai_vacancies.jsonl"
SNAPSHOT = "2026-12-07"

BOARDS = {"gh": ["anthropic", "scaleai", "databricks", "gleanwork"],
          "ashby": ["openai", "cohere", "elevenlabs", "harvey"],
          "lever": ["palantir"]}
URLS = {"gh": "https://boards-api.greenhouse.io/v1/boards/{c}/jobs?content=true",
        "ashby": "https://api.ashbyhq.com/posting-api/job-board/{c}?includeCompensation=true",
        "lever": "https://api.lever.co/v0/postings/{c}?mode=json"}
NAMES = {"anthropic": "Anthropic", "databricks": "Databricks", "gleanwork": "Glean", "scaleai": "Scale AI",
         "openai": "OpenAI", "cohere": "Cohere", "elevenlabs": "ElevenLabs", "harvey": "Harvey", "palantir": "Palantir"}

# інженерні AI-ролі; без PM, strategist, manager, architect — інша робота
ENG = re.compile(r"forward deployed (software )?engineer|forward deployed engineering|ai forward deployed engineer|"
                 r"applied ai engineer|ai engineer|machine learning engineer|ml engineer|frontier agents engineer", re.I)
BAD = re.compile(r"manager|product|strategist|finance|investment|compliance|director|head of|lead -|recruit|architect", re.I)
EU = re.compile(r"london|dublin|paris|munich|germany|amsterdam|netherlands|stockholm|sweden|prague|warsaw|poland|"
                r"europe|united kingdom|belgrade|zurich|madrid|lisbon|remote", re.I)
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]*\w")


def stack_of(title: str) -> str:
    t = title.lower()
    if re.search(r"forward deployed|forward ai deployment|\bfde\b", t):
        return "Forward Deployed Engineer"
    if re.search(r"machine learning|\bml\b|computer vision", t) and not re.search(r"\bai\b|llm|genai", t):
        return "ML Engineer"
    return "AI Engineer"


def text_of(h: str | None) -> str:
    h = html.unescape(h or "")
    h = re.sub(r"<(br|/p|/li|/h\d|/div)[^>]*>", "\n", h)
    h = re.sub(r"<li[^>]*>", "- ", h)
    t = html.unescape(re.sub(r"<[^>]+>", "", h))
    return re.sub(r"\n\s*\n+", "\n\n", re.sub(r"[ \t\xa0]+", " ", t)).strip()


def clean(text: str) -> str:
    """Адреси в оголошеннях — службові (accommodations@…), але в корпусі PII не тримаємо: як у ДЗ1."""
    return EMAIL.sub("[REMOVED]", text)


# ------------------------------------------------------------------ job board'и ------------------------------------
def fetch_ats(out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    for src, companies in BOARDS.items():
        for c in companies:
            req = urllib.request.Request(URLS[src].format(c=c), headers={"User-Agent": "course-project-job-agent"})
            with urllib.request.urlopen(req, timeout=30) as r:
                (out_dir / f"{src}_{c}.json").write_bytes(r.read())
            print(f"{src} {c}")


def ats_rows(path: str):
    base = os.path.basename(path)
    src, co = base.split("_", 1)
    co = co[:-5]
    j = json.load(open(path, encoding="utf-8"))
    if src == "gh":
        for x in j.get("jobs", []):
            yield dict(src="greenhouse", co=co, jid=str(x["id"]), title=x["title"], loc=(x.get("location") or {}).get("name"),
                       pub=(x.get("first_published") or x.get("updated_at") or "")[:10], url=x.get("absolute_url"),
                       text=text_of(x.get("content")), comp=None)
    elif src == "ashby":
        for x in j.get("jobs", []):
            c = x.get("compensation") or {}
            yield dict(src="ashby", co=co, jid=x["id"], title=x["title"], loc=x.get("location"),
                       pub=(x.get("publishedAt") or "")[:10], url=x.get("jobUrl"),
                       text=x.get("descriptionPlain") or text_of(x.get("descriptionHtml")),
                       comp=c.get("compensationTierSummary") or c.get("scrapeableCompensationSalarySummary"))
    elif src == "lever" and isinstance(j, list):
        for x in j:
            body = "\n\n".join([x.get("descriptionPlain") or ""] +
                               [l.get("text", "") + ":\n" + text_of(l.get("content")) for l in x.get("lists", [])] +
                               [x.get("additionalPlain") or ""])
            sr = x.get("salaryRange")
            yield dict(src="lever", co=co, jid=x["id"], title=x["text"], loc=(x.get("categories") or {}).get("location"),
                       pub=dt.datetime.fromtimestamp(x["createdAt"] / 1000, dt.timezone.utc).date().isoformat(),
                       url=x.get("hostedUrl"), text=body.strip(),
                       comp=f"{sr['currency']} {sr['min']}-{sr['max']} per {sr['interval']}" if sr else None)


def pick_ats(ats_dir: Path, n: int = 22, per_company: int = 4, since: str = "2026-06-01") -> list[dict]:
    """Свіжі (з `since`) інженерні AI-ролі; спершу Європа й віддалені, далі з вилкою; ≤ per_company на компанію."""
    cands = [r for p in sorted(glob.glob(str(ats_dir / "*.json"))) for r in ats_rows(p)
             if ENG.search(r["title"]) and not BAD.search(r["title"]) and r["pub"] >= since and len(r["text"]) > 800]
    cands.sort(key=lambda r: (not EU.search(r["loc"] or ""), r["comp"] is None, r["pub"]))
    picked, per, seen = [], {}, set()
    for r in cands:
        key = (r["co"], re.sub(r"[-–,(].*", "", r["title"]).strip().lower())
        if per.get(r["co"], 0) >= per_company or key in seen:
            continue
        per[r["co"]] = per.get(r["co"], 0) + 1
        seen.add(key)
        picked.append(r)
        if len(picked) >= n:
            break
    return picked


# ------------------------------------------------------------------ Djinni -----------------------------------------
def parse_djinni(djinni_dir: Path) -> list[dict]:
    """HTML сторінки вакансії → рядок у форматі djinni_se_raw.jsonl (назва, компанія, опис, сайдбар через « | »)."""
    from bs4 import BeautifulSoup
    rows = []
    for p in sorted(glob.glob(str(djinni_dir / "*.html"))):
        vid = os.path.basename(p)[:-5]
        s = BeautifulSoup(open(p, encoding="utf-8").read(), "html.parser")
        h1 = s.find("h1")
        title = " ".join(h1.get_text(" ").split())
        head = [x for x in (" ".join(t.split()) for t in h1.parent.stripped_strings)
                if x and x not in ("Скопіювати посилання", "Скопійовано")]
        desc = re.sub(r"\n\s*\n+", "\n\n", s.select_one(".job-post__description").get_text("\n").strip())
        side = [x for x in (" ".join(t.split()) for t in (s.find("aside") or s).stripped_strings)
                if x and len(x) < 80 and x != "Країни, де розглядаємо кандидатів"]
        m = re.search(r"Опубліковано \d{1,2} \w+", s.get_text())
        text = "\n\n".join(filter(None, [title, head[1] if len(head) > 1 else None, desc, " | ".join(side)]))
        rows.append({"id": vid, "source": "djinni", "url": "https://djinni.co" + (djinni_dir / f"{vid}.url").read_text().strip(),
                     "keyword": stack_of(title), "title": title, "published": m.group(0) if m else None,
                     "text": clean(text)})
    return rows


# ------------------------------------------------------------------ екстрактор ДЗ1 ----------------------------------
SENIORITY = {"intern": "trainee", "junior": "junior", "middle": "middle", "senior": "senior", "lead": "lead", "head": "lead"}
MONTHLY = {"month": 1, "year": 1 / 12}


def fields_from(posting: dict, posting_lang: str | None) -> dict:
    """JobPosting (ДЗ1) → колонки бази вакансій. Зарплата — USD на місяць, як у решти бази; інші валюти й погодинні
    ставки не перераховуємо (вилка лишається в тексті)."""
    sal = posting.get("salary") or {}
    smin = smax = None
    if sal and sal.get("currency") == "USD" and sal.get("period") in MONTHLY:
        k = MONTHLY[sal["period"]]
        # схема ДЗ1: «період не вказано → month». «$223K – $423K» без періоду — це рік, а не місяць
        if sal["period"] == "month" and max(sal.get("min") or 0, sal.get("max") or 0) > 50000:
            k = MONTHLY["year"]
        smin = round(sal["min"] * k) if sal.get("min") else None
        smax = round(sal["max"] * k) if sal.get("max") else None
    en = next((l["level"] for l in posting.get("languages") or [] if l.get("language") == "en"), None)
    english = {"native": "C2"}.get(en, en) if en and en != "unknown" else None
    if english is None and posting_lang == "en":
        english = "C1"       # міжнародна вакансія без явного рівня: робоча мова англійська (README → «AI-вакансії»)
    fmt = {"remote": "remote", "office": "office", "hybrid": "hybrid", "flexible": "remote,hybrid,office"}.get(
        posting.get("work_format"))
    return {"seniority": SENIORITY.get(posting.get("seniority")), "experience_years": posting.get("experience_years_min"),
            "work_format": fmt, "english": english, "salary_min": smin, "salary_max": smax,
            "cities": ", ".join(posting.get("locations") or []) or None, "company_type": "product", "domain": None,
            "salary_raw": sal or None}


def extract_ats(rows: list[dict]) -> list[dict]:
    import yaml
    from dotenv import load_dotenv
    from jobex.clients import Sampling, make_client
    from jobex.pipeline import Doc, extract_one
    from jobex.prompts import load_prompt
    load_dotenv(ROOT / ".env")
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    mcfg = next(m for m in cfg["models"] if m["id"] == "claude-haiku-5-5")
    client, prompt = make_client(mcfg, cfg["defaults"]), load_prompt("v2")
    out, cost = [], 0.0
    for r in rows:
        head = f"{r['title']}\n{NAMES.get(r['co'], r['co'])}\nLocation: {r['loc']}\n" + (f"Compensation: {r['comp']}\n" if r["comp"] else "")
        text = clean(head + "\n" + r["text"])[:9000]
        vid = f"ats-{r['co']}-{hashlib.sha256(r['jid'].encode()).hexdigest()[:8]}"
        rec = extract_one(client, mcfg, prompt, Sampling("api_default"), Doc(vid, text), "ai-vacancies")
        cost += rec["cost_usd"]
        if rec["status"] not in ("ok", "repaired"):
            print(f"  {vid}: {rec['status']} {rec.get('error') or rec.get('validation_errors')}"[:300])
            continue
        o = rec["output"]
        out.append({"id": vid, "source": r["src"], "url": r["url"], "keyword": stack_of(r["title"]),
                    "title": r["title"].strip(), "company": NAMES.get(r["co"], r["co"]), "published": r["pub"],
                    "text": text, "fields": fields_from(o, o.get("posting_language"))})
        f = out[-1]["fields"]
        print(f"  {vid:26} {out[-1]['keyword']:26} sen={f['seniority']} exp={f['experience_years']} fmt={f['work_format']} "
              f"en={f['english']} $={f['salary_min']}-{f['salary_max']} ({rec['status']})")
    print(f"extraction cost ${cost:.4f}")
    return out


def main() -> None:
    if sys.argv[1:2] == ["fetch-ats"]:
        fetch_ats(Path(sys.argv[2]))
    elif sys.argv[1:2] == ["build"]:
        djinni = parse_djinni(Path(sys.argv[2]))
        ats = extract_ats(pick_ats(Path(sys.argv[3])))
        with OUT.open("w", encoding="utf-8") as f:
            for r in djinni + ats:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        print(f"→ {OUT.relative_to(ROOT)}: {len(djinni)} Djinni + {len(ats)} job board = {len(djinni) + len(ats)}")
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main()
