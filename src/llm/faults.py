"""Імітація збою провайдера моделі (кейс 4): LLM_FAULTS=вид[xN] — як FAULTS для інструментів у кейсі 3.

    503      — провайдер відповідає 5xx (о третій ночі)
    429      — rate limit провайдера
    timeout  — немає відповіді
    xN       — лише перші N викликів, далі модель працює (503x2)

Обгортка ставиться лише на основну модель: запасна (крок 5) працює, тож видно, чи спрацював fallback.
Перевіряє алерт provider_errors і fallback без справжньої аварії.
"""

from src.llm.base import LLMError

KINDS = {"503": "APIStatusError: 503 Service Unavailable", "429": "RateLimitError: 429 Too Many Requests",
         "timeout": "APITimeoutError: Request timed out"}


class FaultyLLM:
    def __init__(self, inner, spec: str):
        kind, _, times = spec.strip().partition("x")
        if kind not in KINDS:
            raise ValueError(f"LLM_FAULTS: невідомий вид {kind!r}; можливі: {sorted(KINDS)}")
        self.inner, self.kind = inner, kind
        self.left = int(times) if times else None
        self.name = inner.name

    def _fail(self) -> bool:
        if self.left is None:
            return True
        if self.left > 0:
            self.left -= 1
            return True
        return False

    def chat(self, *a, **k):
        if self._fail():
            raise LLMError(f"{KINDS[self.kind]} (LLM_FAULTS)")
        return self.inner.chat(*a, **k)

    async def achat(self, *a, **k):
        if self._fail():
            raise LLMError(f"{KINDS[self.kind]} (LLM_FAULTS)")
        return await self.inner.achat(*a, **k)

    def generate_structured(self, *a, **k):
        if self._fail():
            raise LLMError(f"{KINDS[self.kind]} (LLM_FAULTS)")
        return self.inner.generate_structured(*a, **k)

    def __getattr__(self, item):
        return getattr(self.inner, item)
