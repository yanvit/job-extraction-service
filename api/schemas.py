"""Схеми вводу й виводу API. Зайві поля й порожні запити → 422 (FastAPI + Pydantic), а не 500."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SessionId = Field(default=None, pattern=r"^[\w-]{1,64}$", description="id розмови; історія живе session.ttl_s")


class AskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(min_length=1, max_length=2000)
    session_id: str | None = SessionId

    @field_validator("question")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("question is blank")
        return v


class ToolCall(BaseModel):
    tool: str
    ok: bool
    error: str | None = None


class PendingAction(BaseModel):
    action_id: str
    tool: str
    args: dict[str, Any]
    expires_in_s: int


class Link(BaseModel):
    url: str
    title: str | None = None


class VacancyCard(BaseModel):
    id: str
    title: str | None = None
    company: str | None = None
    url: str | None = None
    salary_min: int | None = None          # USD на місяць
    salary_max: int | None = None
    work_format: str | None = None
    english: str | None = None
    seniority: str | None = None
    published: str | None = None           # ISO-дата публікації
    snapshot_at: str | None = None         # дата знімка бази: на неї вакансія ще була відкрита
    source: str | None = None              # djinni | greenhouse | ashby | lever
    closed_at: str | None = None           # живий режим: коли вакансія зникла з job board'а
    verified_open_at: str | None = None    # живий режим: коли вакансію востаннє бачили відкритою


class CVUpload(BaseModel):
    """Резюме: або текст, або PDF у base64 (без multipart — менше залежностей і та сама валідація, що й для JSON)."""
    model_config = ConfigDict(extra="forbid")
    text: str | None = Field(None, max_length=40000)
    pdf_base64: str | None = Field(None, max_length=2_800_000)     # ~2 МБ PDF

    @model_validator(mode="after")
    def _one(self):
        if bool(self.text) == bool(self.pdf_base64):
            raise ValueError("send either text or pdf_base64")
        return self


class AlertCreate(BaseModel):
    """Сповіщення з форми демо: ті самі критерії, що в save_alert (agent/alerts.py → AlertSpec)."""
    model_config = ConfigDict(extra="forbid")
    stack: str | None = Field(None, max_length=40)
    seniority: Literal["trainee", "junior", "middle", "senior", "lead"] | None = None
    work_format: Literal["remote", "office", "hybrid"] | None = None
    city: str | None = Field(None, max_length=40)
    min_salary: int | None = Field(None, ge=0, le=100000)
    min_score: int | None = Field(None, ge=1, le=100)


class CVPatch(BaseModel):
    """Ручна правка профілю з демо (PATCH /v1/cv): лише названі поля, без LLM і без витрат. Значення проходять ту саму
    нормалізацію, що й профіль з резюме (agent/cv.py → CVProfile)."""
    model_config = ConfigDict(extra="forbid")
    skills: list[str] | None = Field(None, max_length=60)
    experience_years: float | None = Field(None, ge=0, le=50)
    seniority: str | None = None
    english: str | None = None
    work_format: list[str] | None = None


class CVProfileOut(BaseModel):
    profile: dict
    updated_at: str | None = None
    cost_usd: float = 0.0


class AskResponse(BaseModel):
    answer: str
    stop_reason: str
    partial: bool
    citations: list[str]
    steps: int
    tools: list[ToolCall]
    cost_usd: float
    cached: bool = False
    trace_id: str
    session_id: str | None = None
    pending_actions: list[PendingAction] = []
    # ДЗ4, failover: null — відповіла основна модель; backup_model — резервна; provider_unavailable — жодна,
    # у відповіді чесне «спробуйте пізніше» (HTTP 200 + Retry-After, а не 500)
    degraded: str | None = None
    retry_after_s: int | None = None
    # id цитати → посилання на вакансію чи документ (api/links.py); у тексті answer лишаються id
    links: dict[str, Link] = {}
    # процитовані вакансії структуровано — UI показує їх картками з міткою свіжості
    vacancies: list[VacancyCard] = []


class JobRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    questions: list[str] = Field(min_length=1, max_length=20)

    @field_validator("questions")
    @classmethod
    def _each(cls, v: list[str]) -> list[str]:
        v = [q.strip() for q in v]
        if any(not q or len(q) > 2000 for q in v):
            raise ValueError("each question must be 1–2000 characters")
        return v


class JobAccepted(BaseModel):
    job_id: str
    status: Literal["queued"] = "queued"
    status_url: str


class JobStatus(BaseModel):
    job_id: str
    status: Literal["queued", "running", "done", "failed"]
    total: int
    done: int
    results: list[AskResponse] = []
    error: str | None = None
    created_at: float
    updated_at: float


class ActionResult(BaseModel):
    action_id: str
    tool: str
    ok: bool
    result: dict[str, Any] | None = None
    error: str | None = None


class FailoverSwitch(BaseModel):
    """Кнопка демо: primary — лежить основна модель, all — усі, off — повернути (лише API_DEMO_FAULTS=1 і адмін)."""
    model_config = ConfigDict(extra="forbid")
    mode: Literal["off", "primary", "all"]
