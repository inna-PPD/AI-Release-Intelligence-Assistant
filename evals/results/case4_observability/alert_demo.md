# Демонстрація алерту provider_errors

2026-12-05 23:08 · API з `LLM_FAULTS=503` (провайдер моделі відповідає 503), Redis у пам'яті · `python scripts/alert_demo.py`

## Запити

- POST /ask #1 → HTTP 503, Retry-After=30, stop_reason=llm_error, answer='Модель недоступна, відповісти зараз не можу.'
- POST /ask #2 → HTTP 503, Retry-After=30, stop_reason=llm_error, answer='Модель недоступна, відповісти зараз не можу.'
- POST /ask #3 → HTTP 503, Retry-After=30, stop_reason=llm_error, answer='Модель недоступна, відповісти зараз не можу.'
- POST /ask #4 → HTTP 503, Retry-After=30, stop_reason=llm_error, answer='Модель недоступна, відповісти зараз не можу.'
- POST /ask #5 → HTTP 503, Retry-After=30, stop_reason=llm_error, answer='Модель недоступна, відповісти зараз не можу.'
- POST /ask #6 → HTTP 503, Retry-After=30, stop_reason=llm_error, answer='Модель недоступна, відповісти зараз не можу.'

## GET /metrics?minutes=5 (помилки)

```json
{
  "http_5xx": 6,
  "http_503": 6,
  "llm_error": 6,
  "llm_error_rate": 1.0,
  "provider_429": 0,
  "guardrail_input_blocks": 0,
  "guardrail_output_actions": 0,
  "dont_know_rate": 0.0,
  "partial_rate": 0.0,
  "fallback_used": 0
}
```

## Рядок алерту з runtime/api.log

```json
{
  "ts": 1796504901.376,
  "event": "alert",
  "alert": "provider_errors",
  "severity": "page",
  "condition": "частка запитів, де модель недоступна (llm_error: 5xx, 429, timeout провайдера) ≥ 20 % за 5 хв",
  "facts": {
    "requests": 6,
    "llm_error_rate": 1.0,
    "provider_429": 0
  },
  "runbook": "1) status.openrouter.ai і openai status; 2) GET /metrics — provider_429 чи 5xx; 3) якщо збій у провайдера довше 15 хв — fallback на запасну модель уже має вмикатись автоматично (крок 5), перевірити, що відповіді йдуть з fallback_model; 4) якщо 429 — перевірити ліміти й баланс акаунта OpenRouter."
}
```
