"""Публічні job board API компаній (Greenhouse, Ashby, Lever): завантаження, розбір і витягування полів.

Ці API призначені для показу вакансій назовні, працюють без авторизації й повертають JSON. Тому їх можна опитувати
за розкладом (agent/vacancy_refresh.py), на відміну від Djinni, який уже блокував IP за часті запити.

Сайдбару Djinni тут немає, тож поля витягує **екстрактор з ДЗ1** (jobex, Haiku 5.5 + промпт v2): рівень лише з явного
маркера, зарплата з періодом, мови. Річні вилки переводимо в USD на місяць, як у решти бази.

Використовують: scripts/build_ai_vacancies.py (разовий знімок) і agent/vacancy_refresh.py (оновлення за розкладом).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import html
import json
import http.client
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Iterator

ROOT = Path(__file__).resolve().parent.parent

BOARDS = {"gh": ["anthropic", "scaleai", "databricks", "gleanwork"],
          "ashby": ["openai", "cohere", "elevenlabs", "harvey"],
          "lever": ["palantir"]}
URLS = {"gh": "https://boards-api.greenhouse.io/v1/boards/{c}/jobs?content=true",
        "ashby": "https://api.ashbyhq.com/posting-api/job-board/{c}?includeCompensation=true",
        "lever": "https://api.lever.co/v0/postings/{c}?mode=json"}
SOURCES = {"gh": "greenhouse", "ashby": "ashby", "lever": "lever"}
NAMES = {"anthropic": "Anthropic", "databricks": "Databricks", "gleanwork": "Glean", "scaleai": "Scale AI",
         "openai": "OpenAI", "cohere": "Cohere", "elevenlabs": "ElevenLabs", "harvey": "Harvey", "palantir": "Palantir"}
USER_AGENT = "course-project-job-agent"

# інженерні AI-ролі; без PM, strategist, manager, architect — інша робота
ENG = re.compile(r"forward deployed (software )?engineer|forward deployed engineering|ai forward deployed engineer|"
                 r"applied ai engineer|ai engineer|machine learning engineer|ml engineer|frontier agents engineer", re.I)
BAD = re.compile(r"manager|product|strategist|finance|investment|compliance|director|head of|lead -|recruit|architect", re.I)
EU = re.compile(r"london|dublin|paris|munich|germany|amsterdam|netherlands|stockholm|sweden|prague|warsaw|poland|"
                r"europe|united kingdom|belgrade|zurich|madrid|lisbon|remote", re.I)
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]*\w")
MIN_TEXT = 800                      # коротші оголошення — заглушки без опису, екстрактору нема з чого брати поля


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


def vacancy_id(company: str, job_id: str) -> str:
    return f"ats-{company}-{hashlib.sha256(job_id.encode()).hexdigest()[:8]}"


def is_engineering(r: dict) -> bool:
    return bool(ENG.search(r["title"])) and not BAD.search(r["title"]) and len(r["text"]) > MIN_TEXT


# ------------------------------------------------------------------ завантаження й розбір ---------------------------
# тимчасові збої: обірване з'єднання на великих board'ах (мегабайти JSON), таймаут, 5xx
TRANSIENT = (http.client.IncompleteRead, ConnectionError, TimeoutError, urllib.error.URLError)


def fetch_board(src: str, company: str, timeout_s: float = 60, attempts: int = 3, backoff_s: float = 5,
                opener=urllib.request.urlopen, sleep=time.sleep) -> object:
    """JSON одного job board'а. Тимчасовий збій → ще до `attempts` спроб з паузою; 4xx не повторюємо (не минеться).
    Остаточну помилку не ловимо: її обробляє той, хто викликає (agent/vacancy_refresh.py → boards_failed)."""
    req = urllib.request.Request(URLS[src].format(c=company), headers={"User-Agent": USER_AGENT})
    for i in range(attempts):
        try:
            with opener(req, timeout=timeout_s) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code < 500 or i == attempts - 1:
                raise
        except TRANSIENT:
            if i == attempts - 1:
                raise
        sleep(backoff_s * (i + 1))


def board_rows(src: str, co: str, j: object) -> Iterator[dict]:
    """JSON job board'а → однакові рядки: src, co, jid, title, loc, pub, url, text, comp."""
    if src == "gh" and isinstance(j, dict):
        for x in j.get("jobs", []):
            yield dict(src="greenhouse", co=co, jid=str(x["id"]), title=x["title"], loc=(x.get("location") or {}).get("name"),
                       pub=(x.get("first_published") or x.get("updated_at") or "")[:10], url=x.get("absolute_url"),
                       text=text_of(x.get("content")), comp=None)
    elif src == "ashby" and isinstance(j, dict):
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


def document(r: dict) -> str:
    """Текст, який бачить екстрактор і який зберігається в базі: шапка (назва, компанія, локація, вилка) + опис."""
    head = (f"{r['title']}\n{NAMES.get(r['co'], r['co'])}\nLocation: {r['loc']}\n"
            + (f"Compensation: {r['comp']}\n" if r["comp"] else ""))
    return clean(head + "\n" + r["text"])[:9000]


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
            "salary_raw": sal or None, "skills": _skills(posting)}


def _skills(posting: dict) -> list[dict]:
    from .vacancy_skills import skills_of          # для підбору під резюме (agent/match.py)
    return skills_of(posting)


Extractor = Callable[[str, str], "tuple[dict | None, float]"]


def make_extractor(model_id: str = "claude-haiku-5-5", prompt_version: str = "v2") -> Extractor:
    """(id, текст) → (поля для бази або None, вартість у $). Платно: один виклик Haiku на вакансію (~$0.0012)."""
    import yaml
    from dotenv import load_dotenv
    from jobex.clients import Sampling, make_client
    from jobex.pipeline import Doc, extract_one
    from jobex.prompts import load_prompt
    load_dotenv(ROOT / ".env")
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    mcfg = next(m for m in cfg["models"] if m["id"] == model_id)
    client, prompt = make_client(mcfg, cfg["defaults"]), load_prompt(prompt_version)

    def extract(vid: str, text: str) -> tuple[dict | None, float]:
        rec = extract_one(client, mcfg, prompt, Sampling("api_default"), Doc(vid, text), "ai-vacancies")
        if rec["status"] not in ("ok", "repaired"):
            return None, rec["cost_usd"]
        o = rec["output"]
        return fields_from(o, o.get("posting_language")), rec["cost_usd"]
    return extract


def record(r: dict, text: str, fields: dict) -> dict:
    """Рядок у форматі data/corpus/ai_vacancies.jsonl (його читає agent/vacancy_db.py → parse)."""
    return {"id": vacancy_id(r["co"], r["jid"]), "source": r["src"], "url": r["url"], "keyword": stack_of(r["title"]),
            "title": r["title"].strip(), "company": NAMES.get(r["co"], r["co"]), "published": r["pub"],
            "text": text, "fields": fields}
