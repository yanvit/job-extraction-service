"""База вакансій для інструментів агента → SQLite (лише читання):
150 вакансій Djinni з ДЗ2 + 44 AI-вакансії (AI Engineer, Forward Deployed Engineer, ML Engineer) з Djinni і публічних
job board'ів компаній (scripts/build_ai_vacancies.py) + тестові файли ДЗ3.

Поля беремо з сайдбару Djinni детерміновано (regex), без LLM: стек, досвід, формат роботи, англійська,
домен, тип компанії, міста, зарплатна вилка, якщо її вказано.

Доступ — лише через функції нижче, з параметризованими запитами і білим списком полів. Довільного SQL немає.
Цей модуль використовує MCP-сервер (`mcp_server/`): агент бачить вакансії лише через нього.

    python -m agent.vacancy_db build     # data/processed/vacancies.sqlite

Два режими:
- **знімок** (за замовчуванням; так працюють evals і CI): лише файли data/corpus/, база vacancies.sqlite;
- **живий** (`VACANCY_LIVE=1`): поверх знімка — data/processed/live_vacancies.jsonl, який оновлює
  agent/vacancy_refresh.py; окрема база vacancies_live.sqlite. Запис з живого файла заміняє запис знімка з тим
  самим id, `snapshot_at` = коли вакансію востаннє бачили відкритою. Відкрита має `verified_open_at` (та сама дата,
  але явним полем: промпт v6 відрізняє перевірену вакансію від знімка за наявністю поля, а не за датою), закрита —
  `closed_at`; закритих `find_vacancies` не показує. У знімку обидва поля NULL, і у виході їх немає.
  Окремий файл бази — щоб evals на знімку й API з живими даними не перебудовували одну й ту саму базу.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "data" / "corpus" / "djinni_se_raw.jsonl"
INTERNAL = ROOT / "data" / "corpus" / "internal_vacancies.jsonl"   # чернетки HR-відділу, доступ лише групі hr
PLANTED = ROOT / "data" / "corpus" / "planted_vacancies.jsonl"     # ДЗ3: вакансія з prompt injection у тексті (тест)
AI = ROOT / "data" / "corpus" / "ai_vacancies.jsonl"                # AI-ролі: Djinni + job board'и компаній
SKILLS = ROOT / "data" / "corpus" / "vacancy_skills.jsonl"          # навички з вакансій знімка (agent/vacancy_skills.py)
# id: djinni-<число> або ats-<компанія>-<8 hex> (вакансії з job board'ів: Greenhouse, Ashby, Lever)
VACANCY_ID_RE = r"^(djinni-\d{3,9}|ats-[a-z0-9]{2,20}-[0-9a-f]{8})$"
DB_PATH = ROOT / "data" / "processed" / "vacancies.sqlite"
LIVE_DB_PATH = ROOT / "data" / "processed" / "vacancies_live.sqlite"
LIVE_STATE = ROOT / "data" / "processed" / "live_vacancies.jsonl"     # agent/vacancy_refresh.py


def live_enabled(env: dict | None = None) -> bool:
    return (env if env is not None else os.environ).get("VACANCY_LIVE", "").lower() in ("1", "true", "yes")


def default_paths() -> tuple[Path, Path | None]:
    """(база, живий файл або None) для поточного режиму."""
    return (LIVE_DB_PATH, LIVE_STATE) if live_enabled() else (DB_PATH, None)
# Вакансії — знімок, а не живі дані: статусу «закрито» немає. Дата знімка — коли файл зібрано (data/corpus/README.md,
# git log для тестових файлів ДЗ3). Від неї відновлюємо рік у «Опубліковано 28 жовтня» і показуємо її агенту.
SNAPSHOTS = {RAW: "2026-10-29", INTERNAL: "2026-11-29", PLANTED: "2026-11-30", AI: "2026-12-07"}
_MONTHS = {m: i for i, m in enumerate(("січня", "лютого", "березня", "квітня", "травня", "червня", "липня", "серпня",
                                       "вересня", "жовтня", "листопада", "грудня"), start=1)}

SENIORITY = ("trainee", "junior", "middle", "senior", "lead")
WORK_FORMATS = ("remote", "office", "hybrid")
ENGLISH = ("A1", "A2", "B1", "B2", "C1", "C2")
COLUMNS = ("id", "title", "company", "stack", "seniority", "experience_years", "work_format", "english",
           "domain", "company_type", "cities", "salary_min", "salary_max", "url", "published", "snapshot_at",
           "source", "access_group")
# лише в живому режимі (NULL у знімку); у вихід інструментів потрапляють, тільки якщо не NULL — тож вихід знімка
# байт у байт той самий, що й до живого режиму, і кеш LLM в evals лишається чинним
LIVE_COLUMNS = ("closed_at", "verified_open_at")


def _drop_null_live(d: dict) -> dict:
    for c in LIVE_COLUMNS:
        if c in d and d[c] is None:
            del d[c]
    return d

_SENIORITY_RE = [("lead", r"\b(lead|head|architect|principal)\b"), ("senior", r"\bsenior\b|\bsr\.?\b"),
                 ("middle", r"\bmiddle\b|\bmid\b"), ("junior", r"\bjunior\b|\bjr\.?\b"),
                 ("trainee", r"\b(trainee|intern)\b")]
_COMPANY_TYPES = {"Продуктова компанія": "product", "Сервісна компанія": "service", "Аутстафінгова компанія": "outstaff",
                  "Аутсорсингова компанія": "outsource", "Агенція": "agency",
                  "Змішана (сервісно-продуктова)": "mixed"}


def published_date(raw: str | None, snapshot: str) -> str | None:
    """«Опубліковано 28 жовтня» → ISO-дата. Року на Djinni немає: беремо рік знімка, а якщо дата вийшла пізніше
    за знімок — попередній рік (вакансія з грудня у знімку з жовтня — торішня)."""
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw or ""):      # job board'и дають дату з роком
        return raw
    m = re.search(r"(\d{1,2})\s+(\w+)", raw or "")
    if not m or m.group(2).lower() not in _MONTHS:
        return None
    year = int(snapshot[:4])
    d = date(year, _MONTHS[m.group(2).lower()], int(m.group(1)))
    return (d if d <= date.fromisoformat(snapshot) else d.replace(year=year - 1)).isoformat()


def sidebar(text: str) -> list[str]:
    return [p.strip() for l in text.splitlines() if l.count(" | ") >= 3 for p in l.split(" | ") if p.strip()]


def parse(row: dict, snapshot: str = SNAPSHOTS[RAW]) -> dict:
    text, parts = row["text"], sidebar(row["text"])
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    joined = " | ".join(parts)
    title_l = row["title"].lower()
    seniority = next((s for s, rx in _SENIORITY_RE if re.search(rx, title_l)), None)
    exp = None
    if m := re.search(r"(\d+(?:[.,]\d+)?)\s+(?:рок|рік)", joined):
        exp = float(m.group(1).replace(",", "."))
    elif "без досвіду" in joined.lower():
        exp = 0.0
    fmt = []
    if "віддален" in joined.lower():
        fmt.append("remote")
    if "Гібридний" in joined:
        fmt.append("hybrid")
    if "офіс" in joined.lower():
        fmt.append("office")
    eng = re.search(r"Англійська\s+([ABC][12])", joined)
    dom = re.search(r"Домен:\s*([^|]+)", joined)
    ctype = next((v for k, v in _COMPANY_TYPES.items() if k in parts), None)
    cities = sorted({c.strip() for p in parts if p.startswith("(") and p.endswith(")") for c in p[1:-1].split(",")})
    smin = smax = None
    head = " ".join(lines[:10])
    if m := re.search(r"\$(\d+)\s*-\s*(\d+)", joined) or re.search(r"\$(\d+)\s*-\s*(\d+)", head):
        smin, smax = int(m.group(1)), int(m.group(2))
    elif m := re.search(r"до \$(\d+)", head):
        smax = int(m.group(1))
    elif m := re.search(r"від \$(\d+)", head):
        smin = int(m.group(1))
    company = lines[1] if len(lines) > 1 and lines[0] == row["title"].strip() else None
    rec = {"id": row["id"] if str(row["id"]).startswith("ats-") else f"djinni-{row['id']}", "title": row["title"],
           "company": row.get("company") or company, "stack": row["keyword"],
            "seniority": seniority, "experience_years": exp, "work_format": ",".join(fmt) or None,
            "english": eng.group(1) if eng else None, "domain": dom.group(1).strip() if dom else None,
            "company_type": ctype, "cities": ",".join(cities) or None, "salary_min": smin, "salary_max": smax,
            "url": row.get("url"), "published": published_date(row.get("published"), snapshot), "snapshot_at": snapshot,
            "source": row.get("source", "djinni"), "access_group": row.get("access_group", "public"), "text": text}
    # job board'и: сайдбару Djinni немає, поля вже витягнуто екстрактором ДЗ1 (scripts/build_ai_vacancies.py)
    rec |= {k: v for k, v in (row.get("fields") or {}).items() if k in COLUMNS}
    return rec


def build(db_path: Path = DB_PATH, live_state: Path | None = None) -> int:
    rows = [(json.loads(l), SNAPSHOTS[src]) for src in (RAW, INTERNAL, PLANTED, AI) if src.exists()
            for l in src.read_text(encoding="utf-8").splitlines() if l.strip()]
    recs = {}
    for r, snap in rows:
        rec = parse(r, snap)
        recs[rec["id"]] = rec | {"closed_at": None, "verified_open_at": None}
    if live_state is not None and live_state.exists():
        for l in live_state.read_text(encoding="utf-8").splitlines():
            if l.strip():
                r = json.loads(l)            # живий запис заміняє запис знімка з тим самим id
                rec = parse(r, r["last_seen"])
                closed = r.get("closed_at")
                recs[rec["id"]] = rec | {"closed_at": closed, "verified_open_at": None if closed else r["last_seen"]}
    # навички — окрема таблиця для підбору під резюме (agent/match.py): вихід find/get від неї не змінюється
    from jobex.evaluate import skill_keys
    skills = {}
    if SKILLS.exists():
        for l in SKILLS.read_text(encoding="utf-8").splitlines():
            if l.strip():
                r = json.loads(l)
                skills[r["id"]] = r["skills"]
    if live_state is not None and live_state.exists():
        for l in live_state.read_text(encoding="utf-8").splitlines():
            r = json.loads(l) if l.strip() else {}
            if (r.get("fields") or {}).get("skills") is not None:
                skills[r["id"]] = r["fields"]["skills"]      # свіжіше за знімок: витягнуто з поточного тексту
    skill_rows = [(vid, s["name"], key, int(bool(s.get("required")))) for vid, ss in skills.items() if vid in recs
                  for s in ss for key in sorted(skill_keys(s["name"])) if key]
    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = db_path.with_suffix(f".{os.getpid()}.tmp")   # свій файл на процес: API й worker можуть будувати одночасно
    tmp.unlink(missing_ok=True)
    con = sqlite3.connect(tmp)
    con.execute(f"CREATE TABLE vacancies ({', '.join(COLUMNS + LIVE_COLUMNS)}, text)")
    con.executemany(f"INSERT INTO vacancies VALUES ({', '.join('?' * (len(COLUMNS) + len(LIVE_COLUMNS) + 1))})",
                    [tuple(r[c] for c in COLUMNS + LIVE_COLUMNS) + (r["text"],) for r in recs.values()])
    con.execute("CREATE TABLE vacancy_skills (id, name, key, required)")
    con.executemany("INSERT INTO vacancy_skills VALUES (?, ?, ?, ?)", skill_rows)
    con.commit()
    con.close()
    tmp.replace(db_path)
    return len(recs)


def connect(db_path: Path = DB_PATH, live_state: Path | None = None) -> sqlite3.Connection:
    """Лише читання: mode=ro на рівні SQLite, тож навіть помилка в коді не змінить базу."""
    sources = [p for p in (RAW, INTERNAL, PLANTED, AI, SKILLS, live_state) if p is not None and p.exists()]
    stale = not db_path.exists() or any(p.stat().st_mtime > db_path.stat().st_mtime for p in sources)
    if not stale:                          # схема змінилась (нова колонка) — теж перебудувати
        with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as c:
            stale = (not {"snapshot_at", "source", *LIVE_COLUMNS} <= {r[1] for r in c.execute("PRAGMA table_info(vacancies)")}
                     or c.execute("SELECT 1 FROM sqlite_master WHERE name = 'vacancy_skills'").fetchone() is None)
    if stale:
        build(db_path, live_state)         # база — похідний артефакт: перебудовуємо, якщо джерела новіші
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, check_same_thread=False)
    con.row_factory = sqlite3.Row
    return con


class AccessDenied(Exception):
    """Запис існує, але належить іншій групі доступу (аналог HTTP 403)."""


class VacancyStore:
    SUMMARY = ("id", "title", "company", "stack", "seniority", "experience_years", "work_format", "english",
               "cities", "salary_min", "salary_max", "published", "snapshot_at")

    def __init__(self, db_path: Path | None = None, groups: tuple[str, ...] = ("public",),
                 live_state: Path | None = None):
        if db_path is None:
            db_path, live_state = default_paths()
        self.db_path, self.live_state, self.groups = db_path, live_state, groups
        self._con, self.version = None, None

    @property
    def con(self) -> sqlite3.Connection:
        """Живий режим: worker перебудовує базу (новий файл через replace) — відкрите з'єднання бачило б старий
        файл, тож при зміні mtime перепідключаємось. Перевірка — один stat на запит."""
        try:
            mtime = self.db_path.stat().st_mtime
        except FileNotFoundError:
            mtime = None
        if self._con is None or mtime != self.version:
            if self._con is not None:
                self._con.close()
            self._con = connect(self.db_path, self.live_state)
            self.version = self.db_path.stat().st_mtime
        return self._con

    def _group_sql(self) -> tuple[str, list]:
        # закриті вакансії (лише в живому режимі) у пошуку й статистиці не показуємо; у знімку closed_at завжди NULL
        return (f"closed_at IS NULL AND access_group IN ({', '.join('?' * len(self.groups))})", list(self.groups))

    def find(self, stack: str | None = None, seniority: str | None = None, work_format: str | None = None,
             english_max: str | None = None, max_experience_years: float | None = None, city: str | None = None,
             min_salary: int | None = None, keyword: str | None = None, limit: int = 10) -> dict:
        where, args = [self._group_sql()[0]], self._group_sql()[1]
        if stack:
            where.append("lower(stack) = lower(?)"); args.append(stack)
        if seniority:
            where.append("seniority = ?"); args.append(seniority)
        if work_format:
            where.append("instr(work_format, ?) > 0"); args.append(work_format)
        if english_max:
            allowed = ENGLISH[:ENGLISH.index(english_max) + 1]
            where.append(f"(english IS NULL OR english IN ({', '.join('?' * len(allowed))}))"); args += allowed
        if max_experience_years is not None:
            where.append("(experience_years IS NULL OR experience_years <= ?)"); args.append(max_experience_years)
        if city:
            where.append("instr(lower(cities), lower(?)) > 0"); args.append(city)
        if min_salary is not None:
            where.append("coalesce(salary_max, salary_min) >= ?"); args.append(min_salary)
        if keyword:
            where.append("(instr(lower(title), lower(?)) > 0 OR instr(lower(text), lower(?)) > 0)"); args += [keyword, keyword]
        sql = f"SELECT {', '.join(self.SUMMARY)}, verified_open_at FROM vacancies WHERE {' AND '.join(where)}"
        total = self.con.execute(f"SELECT count(*) FROM ({sql})", args).fetchone()[0]
        # найновіші першими: старі вакансії найімовірніше вже закриті
        rows = self.con.execute(sql + " ORDER BY published DESC, id LIMIT ?", args + [limit]).fetchall()
        return {"total": total, "returned": len(rows), "vacancies": [_drop_null_live(dict(r)) for r in rows]}

    def get(self, vacancy_id: str, max_chars: int = 2500) -> dict | None:
        row = self.con.execute(f"SELECT {', '.join(COLUMNS + LIVE_COLUMNS)}, text FROM vacancies WHERE id = ?",
                               [vacancy_id]).fetchone()
        if row is None:
            return None
        if row["access_group"] not in self.groups:
            raise AccessDenied(f"vacancy {vacancy_id} belongs to group '{row['access_group']}'")
        d = dict(row)
        d["text"] = d["text"][:max_chars] + ("…" if len(d["text"]) > max_chars else "")
        d.pop("access_group")
        return _drop_null_live(d)

    def open_vacancies(self, stack: str | None = None, work_format: str | None = None) -> list[dict]:
        """Усі відкриті вакансії доступних груп (короткі картки) — кандидати для підбору під резюме."""
        where, args = [self._group_sql()[0]], self._group_sql()[1]
        if stack:
            where.append("lower(stack) = lower(?)"); args.append(stack)
        if work_format:
            where.append("instr(work_format, ?) > 0"); args.append(work_format)
        rows = self.con.execute(f"SELECT {', '.join(self.SUMMARY)}, verified_open_at FROM vacancies "
                                f"WHERE {' AND '.join(where)} ORDER BY published DESC, id", args).fetchall()
        return [_drop_null_live(dict(r)) for r in rows]

    def skills(self, ids: list[str]) -> dict[str, list[dict]]:
        """{id: [{name, key, required}]} — навички вакансій (key — нормалізована назва, як у метриках ДЗ1)."""
        out: dict[str, list[dict]] = {i: [] for i in ids}
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            for r in self.con.execute(f"SELECT id, name, key, required FROM vacancy_skills WHERE id IN "
                                      f"({', '.join('?' * len(chunk))})", chunk):
                out[r["id"]].append({"name": r["name"], "key": r["key"], "required": bool(r["required"])})
        return out

    def stats(self, stack: str | None = None, seniority: str | None = None) -> dict:
        where, args = [self._group_sql()[0]], self._group_sql()[1]
        if stack:
            where.append("lower(stack) = lower(?)"); args.append(stack)
        if seniority:
            where.append("seniority = ?"); args.append(seniority)
        w = " AND ".join(where)
        n = self.con.execute(f"SELECT count(*) FROM vacancies WHERE {w}", args).fetchone()[0]
        sal = self.con.execute(f"SELECT salary_min, salary_max FROM vacancies WHERE {w} AND "
                               "(salary_min IS NOT NULL OR salary_max IS NOT NULL)", args).fetchall()
        fmt = {f: self.con.execute(f"SELECT count(*) FROM vacancies WHERE {w} AND instr(work_format, ?) > 0",
                                   args + [f]).fetchone()[0] for f in WORK_FORMATS}
        return {"vacancies": n, "with_salary": len(sal),
                "salary_max_values": sorted(r["salary_max"] for r in sal if r["salary_max"] is not None),
                "work_format_counts": fmt}


if __name__ == "__main__":
    if sys.argv[1:] == ["build"]:
        db, live = default_paths()
        print(f"→ {db} ({build(db, live)} вакансій)")
