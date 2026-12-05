PYTHON ?= python

run:  ## повний прогін: усі моделі × конфіги семплінгу → results/
	$(PYTHON) main.py run

smoke:  ## швидка перевірка на 3 текстах лише провайдерською моделлю
	$(PYTHON) main.py run --models provider --sampling A --limit 3

case2:  ## кейс 2: ingest → якість пошуку → evals відповідей (код 1, якщо метрика нижче порогу)
	$(PYTHON) main.py case2

ask:  ## кейс 2: make ask Q="питання"
	$(PYTHON) main.py ask "$(Q)"

agent:  ## кейс 3: make agent Q="питання"
	$(PYTHON) main.py agent "$(Q)"

agent-eval:  ## кейс 3: набір задач агента → evals/results/agent/
	$(PYTHON) main.py agent-eval

api:  ## кейс 4: API локально без Docker (Redis у пам'яті) → http://localhost:8000/docs
	REDIS_URL=memory:// $(PYTHON) -m uvicorn src.api.app:app --port 8000

up:  ## кейс 4: API + Redis у Docker
	docker compose up --build

test:
	$(PYTHON) -m pytest -q

.PHONY: run smoke case2 ask agent agent-eval api up test
