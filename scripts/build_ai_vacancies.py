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

import glob
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))           # jobex (ДЗ1) і agent — пакети в корені репозиторію
from agent.ats import (BOARDS, EU, board_rows, clean, document, fetch_board, is_engineering,  # noqa: E402
                       make_extractor, record, stack_of, vacancy_id)

OUT = ROOT / "data" / "corpus" / "ai_vacancies.jsonl"
SNAPSHOT = "2026-12-07"


# ------------------------------------------------------------------ job board'и ------------------------------------
def fetch_ats(out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    for src, companies in BOARDS.items():
        for c in companies:
            (out_dir / f"{src}_{c}.json").write_text(json.dumps(fetch_board(src, c)), encoding="utf-8")
            print(f"{src} {c}")


def ats_rows(path: str):
    src, co = os.path.basename(path)[:-5].split("_", 1)
    yield from board_rows(src, co, json.load(open(path, encoding="utf-8")))


def pick_ats(ats_dir: Path, n: int = 22, per_company: int = 4, since: str = "2026-06-01") -> list[dict]:
    """Свіжі (з `since`) інженерні AI-ролі; спершу Європа й віддалені, далі з вилкою; ≤ per_company на компанію."""
    cands = [r for p in sorted(glob.glob(str(ats_dir / "*.json"))) for r in ats_rows(p)
             if is_engineering(r) and r["pub"] >= since]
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
def extract_ats(rows: list[dict]) -> list[dict]:
    extract, out, cost = make_extractor(), [], 0.0
    for r in rows:
        text, vid = document(r), vacancy_id(r["co"], r["jid"])
        fields, c = extract(vid, text)
        cost += c
        if fields is None:
            print(f"  {vid}: extraction failed")
            continue
        out.append(record(r, text, fields))
        f = out[-1]["fields"]
        print(f"  {vid:26} {out[-1]['keyword']:26} sen={f['seniority']} exp={f['experience_years']} fmt={f['work_format']} "
              f"en={f['english']} $={f['salary_min']}-{f['salary_max']}")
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
