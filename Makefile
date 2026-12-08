PY ?= python3

.PHONY: api api-failover worker up up-guest vacancies-refresh api-test bench alert-demo test agent agent-test agent-evals mcp install check run quick eval report regress golden corpus ingest chunks index eval-retrieval ask evals calibrate-export calibrate rag

install:            ## встановити залежності
	$(PY) -m pip install -r requirements.txt

check:              ## перевірити ключ API і Ollama
	$(PY) main.py check

run:                ## повний прогін: усі моделі × промпти × семплінг на всіх 34 текстах -> eval -> REPORT.md
	$(PY) main.py all

quick:              ## швидко: лише golden set (10 текстів)
	$(PY) main.py all --docs golden

eval:
	$(PY) main.py eval

report:             ## перегенерувати таблиці REPORT.md і results/golden_diff.md з наявних results/runs
	$(PY) main.py eval && $(PY) main.py report

regress:            ## регресія промптів v1 -> v2 на golden set (модель: MODEL=...)
	$(PY) main.py regress --model $(or $(MODEL),claude-haiku-5-5) --baseline v1 --candidate v2

golden:             ## перевірити golden set і згенерувати data/golden_review.md
	$(PY) -m jobex.golden check && $(PY) -m jobex.golden review

corpus:             ## ДЗ2: завантажити довідкові документи з data/sources/manifest.yaml у data/docs/
	$(PY) scripts/fetch_corpus.py

ingest:             ## ДЗ2: вакансії → Markdown, документи → очищені блоки (data/processed/), дедуплікація
	$(PY) scripts/build_vacancy_md.py && $(PY) -m rag.ingest

chunks: ingest      ## ДЗ2: structure-aware chunking + порівняння з фіксованим розміром
	$(PY) -m rag.chunking --compare

index:              ## ДЗ2: ембеддинги (e5-small, кеш) → Qdrant; structure-aware + fixed для порівняння
	$(PY) -m rag.index --chunks structure && $(PY) -m rag.index --chunks fixed

eval-retrieval:     ## ДЗ2: recall@k і MRR на 15 питаннях для vector / bm25 / hybrid / hybrid+rerank (structure vs fixed)
	$(PY) -m rag.eval_retrieval

ask:                ## ДЗ2: відповідь з джерелами, напр. make ask Q="Який ліміт доходу ФОП 3 групи у 2026?"
	$(PY) -m rag.answer "$(Q)"

evals:              ## ДЗ2: тестсет → відповіді → детерміновані метрики + LLM-суддя + faithfulness → пороги (exit 1 нижче порогу)
	$(PY) -m evals.run

calibrate-export:   ## ДЗ2: лист для ручної оцінки відповідей (evals/calibration/sheet.yaml)
	$(PY) -m evals.calibrate export

calibrate:          ## ДЗ2: згода LLM-судді з ручною оцінкою → evals/results/calibration.md
	$(PY) -m evals.calibrate score

rag:                ## ДЗ2 однією командою: корпус → чанки → індекс → retrieval eval → RAG evals
	$(MAKE) corpus chunks index eval-retrieval evals

agent:              ## ДЗ3: запитати агента, напр. make agent Q="Знайди remote Rust вакансії" (FAULTS=search_corpus:503 — збій)
	$(PY) -m agent "$(Q)"

mcp:                ## ДЗ3: MCP-сервер вакансій окремо (stdio; агент сам запускає його як підпроцес). ROLE=hr — інша роль
	VACANCY_MCP_ROLE=$(or $(ROLE),public) $(PY) -m mcp_server.vacancies

agent-test:         ## ДЗ3: юніт-тести агента (фейкова модель, без API)
	$(PY) -m pytest agent mcp_server -q

agent-evals:        ## ДЗ3: набір задач агента → перевірки → evals/results/agent/ (REPEATS=3 — стабільність)
	$(PY) -m evals.agent_run --repeats $(or $(REPEATS),1)

up:                 ## ДЗ4 однією командою: індекс (якщо ще немає) → docker compose (API + worker + Redis)
	@test -d data/index/qdrant || $(MAKE) corpus chunks index
	docker compose up --build

vacancies-refresh:  ## живі вакансії: один прогін оновлення job board'ів (платно лише за нові, ~$0.0012 кожна)
	$(PY) -m agent.vacancy_refresh

up-guest:           ## ДЗ4: те саме, що make up, але з гостьовим режимом демо (вхід без ключа, ліміти гостя)
	API_GUEST=1 $(MAKE) up

api:                ## ДЗ4: API локально (потрібен Redis: redis-server або docker compose up redis)
	$(PY) -m uvicorn api.main:app --port $(or $(PORT),8000)

api-failover:       ## ДЗ4, демо: другий API на :8011, основна модель «лежить» (FAULTS=llm:529) → відповідає резервна; FAULTS=provider:503 — обидві
	FAULTS=$(or $(FAULTS),llm:529) $(PY) -m uvicorn api.main:app --port $(or $(PORT),8011)

worker:             ## ДЗ4: worker фонових задач локально
	$(PY) -m api.worker

api-test:           ## ДЗ4: тести API (fakeredis + фейкова модель, без мережі)
	$(PY) -m pytest api -q

bench:              ## ДЗ4: затримка й вартість через API, 3 × 20 запитів (платно, ~$0.1); PROMPT_CACHE=off — базова лінія
	$(PY) -m bench.run --label $(or $(LABEL),prompt_cache) --prompt-cache $(or $(PROMPT_CACHE),on) --runs $(or $(RUNS),3)

alert-demo:         ## ДЗ4: доказ, що алерт provider_degraded спрацьовує (справжній API, провайдер «лежить», без витрат)
	PY=$(PY) ./scripts/alert_demo.sh

test:               ## усі юніт-тести, як у CI
	$(PY) -m pytest evals/test_scoring.py agent mcp_server api -q
