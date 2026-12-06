"""Failover моделі (кейс 4, крок 5): основна модель → запасна в іншого провайдера → чесна деградація.

- Основна (gpt-4o-mini, OpenAI) не відповіла після своїх повторів (5xx, 429, timeout) → той самий крок агента
  виконує запасна (claude-haiku-5.5, Anthropic): збій одного провайдера не зупиняє сервіс.
- Circuit breaker: після збою основної наступні `breaker_s` секунд запити йдуть одразу на запасну — інакше кожен
  користувач чекав би повтори основної (секунди) перед fallback. Потім основна пробується знову.
- Обидві недоступні → LLMError → агент повертає «модель недоступна», API — 503 з Retry-After, а не 500.

У trace кожен виклик моделі має model і fallback=true/false; метрика fallback_used і алерт provider_errors
рахують збої основної, навіть коли користувачі через fallback нічого не помітили.
"""

import asyncio
import threading
import time

from src.llm.base import LLMError


class FallbackLLM:
    def __init__(self, primary, secondary, breaker_s: float = 60, prices: dict | None = None):
        self.primary, self.secondary = primary, secondary
        self.name = primary.name
        self.breaker_s = breaker_s
        self.prices = prices or {}             # модель → ціна за 1M токенів: вартість рахується за тією, що відповіла
        self._open_until = 0.0
        self._lock = threading.Lock()
        self.last_error: str | None = None

    def _primary_open(self) -> bool:
        return time.monotonic() < self._open_until

    def _trip(self, error: Exception) -> None:
        with self._lock:
            self._open_until = time.monotonic() + self.breaker_s
            self.last_error = str(error)

    @staticmethod
    def _mark(result, model: str, fallback: bool, reason: str | None = None):
        result.model = getattr(result, "model", None) or model
        result.fallback = fallback
        result.fallback_reason = reason
        return result

    def chat(self, *a, **k):
        reason = "circuit_open" if self._primary_open() else None
        if reason is None:
            try:
                return self._mark(self.primary.chat(*a, **k), self.primary.name, False)
            except LLMError as e:
                self._trip(e)
                reason = str(e)[:120]
        try:
            return self._mark(self.secondary.chat(*a, **k), self.secondary.name, True, reason)
        except LLMError as e:
            raise LLMError(f"основна: {reason}; запасна: {e}") from e

    async def achat(self, *a, **k):
        reason = "circuit_open" if self._primary_open() else None
        if reason is None:
            try:
                return self._mark(await self.primary.achat(*a, **k), self.primary.name, False)
            except LLMError as e:
                self._trip(e)
                reason = str(e)[:120]
        try:
            if hasattr(self.secondary, "achat"):
                r = await self.secondary.achat(*a, **k)
            else:
                k.pop("on_token", None)
                r = await asyncio.to_thread(self.secondary.chat, *a, **k)
            return self._mark(r, self.secondary.name, True, reason)
        except LLMError as e:
            raise LLMError(f"основна: {reason}; запасна: {e}") from e

    def generate_structured(self, *a, **k):
        try:
            return self.primary.generate_structured(*a, **k)
        except LLMError:
            return self.secondary.generate_structured(*a, **k)

    def price_for(self, model: str | None, default: dict) -> dict:
        return self.prices.get(model, default)
