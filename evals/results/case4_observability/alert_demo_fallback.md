# Демонстрація алерту provider_errors

2026-12-06 16:09 · API з `LLM_FAULTS=503` (провайдер моделі відповідає 503), Redis у пам'яті · запасна модель увімкнена · `python scripts/alert_demo.py --fallback`

## Запити

- POST /ask #1 → HTTP 200, Retry-After=None, stop_reason=answered, answer='У трекері немає відкритих дефектів для релізу 1.5.0 [tracker].\n\nЯкщо потрібно, можу перевірити всі дефекти цього релізу (включно із закритими) або статус самого'
- POST /ask #2 → HTTP 200, Retry-After=None, stop_reason=answered, answer='У трекері немає відкритих дефектів для релізу 1.5.1 [tracker].'
- POST /ask #3 → HTTP 200, Retry-After=None, stop_reason=answered, answer='У релізі 1.5.2 відкрито 3 дефекти [tracker]:\n\n1. **DEF-109** (high), prod: вкладка «Ризики» в Project Hub не відкривається для ролі Viewer. Компонент: model_dri'
- POST /ask #4 → HTTP 200, Retry-After=None, stop_reason=answered, answer='У трекері немає відкритих дефектів для релізу 1.5.3 [tracker].\n\nЯкщо потрібні і закриті дефекти цього релізу, можу перевірити й їх.'
- POST /ask #5 → HTTP 200, Retry-After=None, stop_reason=answered, answer='У трекері немає відкритих дефектів для релізу 1.5.4 [tracker].\n\nЯкщо потрібно, можу перевірити закриті дефекти цього релізу або скласти список дефектів за іншою'
- POST /ask #6 → HTTP 200, Retry-After=None, stop_reason=answered, answer='У трекері немає відкритих дефектів, знайдених у версії 1.5.5 [tracker].\n\nЯкщо потрібні всі дефекти цієї версії, включно з виправленими, можу перевірити й їх.'

## GET /metrics?minutes=5 (помилки)

```json
{
  "http_5xx": 0,
  "http_503": 0,
  "llm_error": 0,
  "llm_error_rate": 0.0,
  "provider_429": 0,
  "guardrail_input_blocks": 0,
  "guardrail_output_actions": 0,
  "dont_know_rate": 0.0,
  "partial_rate": 0.0,
  "fallback_used": 6,
  "primary_failure_rate": 1.0
}
```

## Рядок алерту з runtime/api.log

```json
{
  "ts": 1796566144.803,
  "event": "alert",
  "alert": "provider_errors",
  "severity": "page",
  "condition": "частка запитів, де основна модель не відповіла (5xx, 429, timeout провайдера; відповіла запасна або ніхто) ≥ 20 % за 5 хв",
  "facts": {
    "requests": 6,
    "primary_failure_rate": 1.0,
    "llm_error_rate": 0.0,
    "fallback_used": 6,
    "provider_429": 0
  },
  "runbook": "1) status.openrouter.ai і status.openai.com; 2) GET /metrics: fallback_used > 0 і llm_error = 0 — сервіс працює на запасній моделі (claude-haiku), користувачі отримують відповіді, стежити; llm_error > 0 — лягла й запасна, користувачі бачать 503 «спробуйте пізніше»: змінити fallback_model у config/agent.yaml на модель третього провайдера й перезапустити; 3) provider_429 > 0 — ліміти й баланс акаунта OpenRouter."
}
```
