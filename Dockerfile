# API і worker агента (ДЗ4). Один образ — дві команди (див. compose.yaml).
# Дані (data/: індекс, база вакансій, пам'ять, outbox) монтуються з хоста: індекс будується `make index`,
# а тексти документів захищені авторським правом і в образ не потрапляють.
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TOKENIZERS_PARALLELISM=false \
    HF_HOME=/hf \
    RAG_INDEX_COPY=1

WORKDIR /app

# CPU-only torch окремим шаром: без нього pip тягне CUDA (~2 ГБ)
RUN pip install torch --index-url https://download.pytorch.org/whl/cpu
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY config.yaml ./
# jobex (ДЗ1) — екстрактор і нормалізація навичок: їх імпортують підбір під резюме (agent/match.py → MCP-сервер),
# розбір CV (agent/cv.py) і оновлення живих вакансій (agent/ats.py)
COPY jobex/ jobex/
COPY agent/ agent/
COPY api/ api/
COPY mcp_server/ mcp_server/
COPY rag/ rag/
COPY prompts/ prompts/

RUN useradd --create-home --uid 1000 app && mkdir -p /hf && chown app /hf
USER app

EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --start-period=180s CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8000/health').status==200 else 1)"
CMD ["uvicorn", "api.main:app", "--host", "0.0.0.0", "--port", "8000"]
