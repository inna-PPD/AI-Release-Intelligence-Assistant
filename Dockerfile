# API кейсу 4: агент кейсу 3 + MCP-сервер трекера (підпроцес) у одному образі; Redis — окремий сервіс у compose.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app

# спершу залежності (шар кешується, поки не змінився pyproject.toml), потім код
COPY pyproject.toml ./
RUN mkdir -p src && touch src/__init__.py && pip install -e ".[dev]"

COPY . .
RUN pip install --no-deps -e . && useradd --create-home app && mkdir -p runtime .cache/models && chown -R app runtime .cache data
USER app

EXPOSE 8000
# моделі embeddings і reranker (~1.8 ГБ) завантажуються при першому старті у volume .cache/models
CMD ["uvicorn", "src.api.app:app", "--host", "0.0.0.0", "--port", "8000"]
