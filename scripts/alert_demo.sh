#!/bin/bash
# Доказ, що алерт provider_degraded спрацьовує на справжньому API (README «Алерти»). Без витрат: до моделі
# запити не доходять — ANTHROPIC_BASE_URL вказує на закритий порт, тобто «провайдер лежить».
# Потрібні redis-server і модель embedding у кеші HF. Запуск: make alert-demo  →  bench/results/alert_demo.log
set -u
cd "$(dirname "$0")/.."
PY=${PY:-python3}
LOG=${TMPDIR:-/tmp}/alert_demo_api.log
OUT=bench/results/alert_demo.log
redis-server --port 6390 --save "" --appendonly no --daemonize yes >/dev/null && sleep 0.5
redis-cli -p 6390 flushall >/dev/null
export REDIS_URL=redis://localhost:6390/0 API_KEYS=demo-key:demo API_ADMINS=demo API_WARMUP=0 \
       ANTHROPIC_BASE_URL=http://127.0.0.1:9 TOKENIZERS_PARALLELISM=false
$PY -m uvicorn api.main:app --port 8011 > "$LOG" 2>&1 &
PID=$!
for _ in $(seq 1 60); do curl -sf localhost:8011/health >/dev/null && break; sleep 0.5; done
{
  echo "# $(date -u +%Y-%m-%dT%H:%MZ) — провайдер недоступний, 5 запитів у /v1/ask"
  for i in 1 2 3 4 5; do
    curl -s -o /dev/null -w "POST /v1/ask → HTTP %{http_code}\n" localhost:8011/v1/ask -H "X-API-Key: demo-key" \
         -H "Content-Type: application/json" -d "{\"question\": \"Яка ставка військового збору? ($i)\"}"
  done
  echo "# GET /metrics (errors, alerts)"
  curl -s localhost:8011/metrics -H "X-API-Key: demo-key" | $PY -c \
    "import sys,json; d=json.load(sys.stdin); print(json.dumps({k: d[k] for k in ('errors','alerts')}, ensure_ascii=False, indent=1))"
  echo "# наступна перевірка алертів (раз на хвилину) — рядок з лога API:"
  sleep 65
  grep '"event": "alert"' "$LOG"
} | tee "$OUT"
kill $PID; wait $PID 2>/dev/null
redis-cli -p 6390 shutdown nosave >/dev/null 2>&1
