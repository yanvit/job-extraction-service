"""Профіль кандидата з резюме (CV) — для підбору вакансій (agent/match.py).

Що відбувається з резюме:
1. **Текст.** Вставлений текст або PDF (pypdf, до 10 сторінок). Понад `MAX_CHARS` символів обрізаємо.
2. **Контакти маскуються до моделі** (agent/guard.py → redact: email, телефон, ІПН, картка) і прибираються посилання
   (LinkedIn, GitHub, Telegram): у запит до моделі вони не потрапляють.
3. **Один виклик моделі** (Haiku 5.5, промпт prompts/cv/v1) → `CVProfile`: навички, досвід, рівень, англійська,
   ролі, формат. Ні імені, ні контактів у схемі немає; ролі поза списком стеків бази відкидаються.
4. **Зберігається лише профіль** — `data/memory/<клієнт>.cv.json` (не в git, як і пам'ять). Сирий текст CV не
   пишеться нікуди: ні на диск, ні в Redis, ні в лог. Профіль можна подивитись і видалити (API: GET / DELETE /v1/cv).

Профіль задає лише людина (завантаженням через API), а не модель: інструмент агента `match_vacancies` його тільки
читає. Так текст вакансії чи документа не може «переписати» резюме користувача.
"""
from __future__ import annotations

import io
import json
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .guard import redact
from .memory import MEMORY_DIR

ROOT = Path(__file__).resolve().parent.parent
CV_PROMPT = "v1"
MAX_CHARS = 20000
MAX_PDF_PAGES = 10
MAX_PDF_BYTES = 2_000_000
STACKS = ("Python", "Java", "JavaScript", "Node.js", "PHP", ".NET", "Golang", "iOS", "Android", "React Native", "C++",
          "Data Engineer", "Data Science", "Rust", "Flutter", "Ruby", "Scala", "AI Engineer", "Forward Deployed Engineer",
          "ML Engineer")
_LINK = re.compile(r"(https?://\S+|www\.\S+|\b(?:linkedin\.com|github\.com|t\.me|gitlab\.com)/\S*)", re.I)


def _clean(v) -> str | None:
    """Рядок без лапок і пробілів по краях; порожнє, null-подібне чи не рядок → None."""
    if not isinstance(v, str):
        return None
    s = v.strip().strip("\"'«»“”").strip()
    return None if s.lower() in ("", "null", "none", "n/a", "unknown") else s


_CEFR_NAMES = {"beginner": "A1", "elementary": "A2", "pre-intermediate": "A2", "intermediate": "B1",
               "upper-intermediate": "B2", "upper intermediate": "B2", "advanced": "C1", "proficient": "C2",
               "proficiency": "C2", "fluent": "C1", "native": "C2"}
_LEVEL_NAMES = {"intern": "trainee", "jr": "junior", "mid": "middle", "mid-level": "middle", "sr": "senior",
                "team lead": "lead", "tech lead": "lead", "teamlead": "lead", "techlead": "lead", "principal": "lead",
                "staff": "lead"}


class CVError(ValueError):
    """Резюме не вдалося прочитати чи розібрати: текст помилки можна показати людині."""


class CVProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    skills: list[str] = Field(default_factory=list, max_length=40,
                              description="Technologies the candidate has worked with, canonical English names, strongest first.")
    experience_years: float | None = Field(None, ge=0, le=50, description="Total commercial development experience in years.")
    seniority: Literal["trainee", "junior", "middle", "senior", "lead"] | None = Field(
        None, description="Level the candidate states themselves; null if not stated.")
    english: Literal["A1", "A2", "B1", "B2", "C1", "C2"] | None = Field(None, description="Stated CEFR English level.")
    roles: list[str] = Field(default_factory=list, max_length=3, description="1-3 roles from the allowed list.")
    work_format: list[Literal["remote", "office", "hybrid"]] = Field(default_factory=list)

    @field_validator("skills")
    @classmethod
    def _skills(cls, v: list[str]) -> list[str]:
        out, seen = [], set()
        for s in v:
            s = " ".join(str(s).split())[:40]
            if s and s.lower() not in seen:
                seen.add(s.lower())
                out.append(s)
        return out

    # Необов'язкові enum-поля: модель інколи пише «"C1"» (з лапками всередині), «Upper-Intermediate», «Senior».
    # Строгий Literal відкидав через це весь профіль (HTTP 422). Нормалізуємо; нерозпізнане → None (у оцінці — нейтрально).
    @field_validator("english", mode="before")
    @classmethod
    def _english(cls, v):
        s = _clean(v)
        if s is None:
            return None
        s = _CEFR_NAMES.get(s.lower(), s.upper())
        m = re.match(r"^([ABC][12])\b", s)
        return m.group(1) if m else None

    @field_validator("seniority", mode="before")
    @classmethod
    def _seniority(cls, v):
        s = _clean(v)
        if s is None:
            return None
        s = s.lower()
        s = _LEVEL_NAMES.get(s, s)
        return s if s in ("trainee", "junior", "middle", "senior", "lead") else None

    @field_validator("work_format", mode="before")
    @classmethod
    def _formats(cls, v):
        items = v if isinstance(v, list) else [v] if v else []
        out = []
        for x in items:
            s = (_clean(x) or "").lower()
            s = {"remotely": "remote", "onsite": "office", "on-site": "office"}.get(s, s)
            if s in ("remote", "office", "hybrid") and s not in out:
                out.append(s)
        return out

    @field_validator("skills", mode="before")
    @classmethod
    def _skills_cap(cls, v):
        """Без повторів і не більше 40 — до перевірки довжини: довше резюме не причина для 422."""
        if not isinstance(v, (list, tuple)):
            return v
        out, seen = [], set()
        for x in v:
            x = " ".join(str(x).split())[:40]
            if x and x.lower() not in seen:
                seen.add(x.lower())
                out.append(x)
        return out[:40]

    @field_validator("roles", mode="before")
    @classmethod
    def _roles(cls, v):
        # модель інколи пише роль, якої немає в базі («Backend Developer») — така роль фільтр не знайде, відкидаємо
        known = {s.lower(): s for s in STACKS}
        return [known[str(r).lower()] for r in (v or []) if str(r).lower() in known][:3]


# ------------------------------------------------------------------ текст резюме ---------------------------------
def pdf_text(data: bytes) -> str:
    if len(data) > MAX_PDF_BYTES:
        raise CVError(f"PDF більший за {MAX_PDF_BYTES // 1_000_000} МБ")
    from pypdf import PdfReader
    try:
        reader = PdfReader(io.BytesIO(data))
        pages = reader.pages[:MAX_PDF_PAGES]
        text = "\n".join(p.extract_text() or "" for p in pages)
    except Exception as e:                        # noqa: BLE001 — зламаний або зашифрований PDF
        raise CVError(f"не вдалося прочитати PDF ({type(e).__name__})") from e
    if len(text.strip()) < 200:
        raise CVError("у PDF майже немає тексту (можливо, це скан). Вставте текст резюме вручну")
    return text


def prepare(text: str) -> str:
    """Текст, який піде в модель: без контактів і посилань, з нормалізованими пробілами, не довший за MAX_CHARS."""
    text = _LINK.sub("[LINK]", redact(text))
    text = re.sub(r"[ \t\xa0]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text).strip()
    if len(text) < 200:
        raise CVError("резюме закоротке: потрібно щонайменше 200 символів тексту")
    return text[:MAX_CHARS]


# ------------------------------------------------------------------ витягування профілю ----------------------------
Extract = Callable[[str], "tuple[dict | None, float]"]


def make_extractor(model_id: str = "claude-haiku-5-5") -> Extract:
    """Текст CV (уже після `prepare`) → (сирий dict профілю або None, вартість у $). Один виклик + ретраї клієнта."""
    import yaml
    from dotenv import load_dotenv
    from jobex.clients import Sampling, make_client
    from jobex.schema import inline_refs
    load_dotenv(ROOT / ".env")
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    mcfg = next(m for m in cfg["models"] if m["id"] == model_id)
    client, price = make_client(mcfg, cfg["defaults"]), mcfg["price_per_mtok"]
    system = (ROOT / "prompts" / "cv" / CV_PROMPT / "system.md").read_text(encoding="utf-8")
    schema = inline_refs(CVProfile.model_json_schema())

    def extract(text: str) -> tuple[dict | None, float]:
        resp = client.extract(system, f"Резюме:\n\n{text}", schema, Sampling("api_default"))
        cost = resp.input_tokens / 1e6 * price["input"] + resp.output_tokens / 1e6 * price["output"]
        return resp.data, round(cost, 6)
    return extract


def extract_profile(text: str, extract: Extract) -> tuple[CVProfile, float]:
    """Текст резюме → профіль. Невалідна відповідь моделі → CVError (людина бачить помилку, а не порожній профіль)."""
    data, cost = extract(prepare(text))
    try:
        profile = CVProfile.model_validate(data or {})
    except Exception as e:                        # noqa: BLE001 — pydantic ValidationError
        raise CVError("не вдалося розібрати резюме: модель повернула профіль у неправильному форматі") from e
    if not profile.skills and not profile.roles:
        raise CVError("у резюме не знайшлося навичок чи ролі розробника")
    return profile, cost


# ------------------------------------------------------------------ зберігання ------------------------------------
class ProfileStore:
    """Профіль одного клієнта: data/memory/<клієнт>.cv.json. Лише профіль і дата — без тексту резюме."""

    def __init__(self, user_id: str, root: Path = MEMORY_DIR):
        if not re.fullmatch(r"[\w-]{1,64}", user_id):
            raise ValueError("bad user_id")
        self.path, self._lock = root / f"{user_id}.cv.json", threading.Lock()

    def load(self) -> dict | None:
        """{"profile": {...}, "updated_at": ISO} або None."""
        if not self.path.exists():
            return None
        d = json.loads(self.path.read_text(encoding="utf-8"))
        return {"profile": CVProfile.model_validate(d["profile"]).model_dump(), "updated_at": d.get("updated_at")}

    def save(self, profile: CVProfile) -> dict:
        rec = {"profile": profile.model_dump(), "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "prompt": CV_PROMPT}
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(self.path)
        return {"profile": rec["profile"], "updated_at": rec["updated_at"]}

    def delete(self) -> bool:
        with self._lock:
            existed = self.path.exists()
            self.path.unlink(missing_ok=True)
        return existed
