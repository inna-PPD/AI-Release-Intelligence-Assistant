"""Провайдерські моделі через OpenRouter (OpenAI-сумісний API) зі structured output."""

import asyncio
import os
import time
from typing import Callable

from openai import APIConnectionError, APIStatusError, APITimeoutError, AsyncOpenAI, OpenAI, RateLimitError
from openai.lib._pydantic import to_strict_json_schema
from pydantic import BaseModel

from .base import ChatResult, LLMError, LLMResult, SamplingParams, ToolCall

BASE_URL = "https://openrouter.ai/api/v1"
RETRYABLE = (APIConnectionError, APITimeoutError, RateLimitError)


def cached(usage) -> int:
    """Скільки вхідних токенів провайдер узяв з кешу промптів (OpenAI кешує префікс ≥ 1024 токенів автоматично)."""
    details = getattr(usage, "prompt_tokens_details", None) if usage else None
    return int(getattr(details, "cached_tokens", 0) or 0) if details else 0


class OpenRouterClient:
    def __init__(self, model: str, timeout_s: float = 60, retries: int = 2):
        api_key = os.getenv("OPENROUTER_API_KEY")
        if not api_key:
            raise LLMError("OPENROUTER_API_KEY не задано: скопіюйте .env.example у .env і впишіть ключ")
        self.name = model
        self.retries = retries
        # власні повтори нижче, тому вбудовані в SDK вимикаємо
        self._client = OpenAI(base_url=BASE_URL, api_key=api_key, timeout=timeout_s, max_retries=0)
        # асинхронний клієнт для API (кейс 4): створюється разом з об'єктом, а об'єкт — один раз у lifespan,
        # тож пул з'єднань спільний для всіх запитів
        self._aclient = AsyncOpenAI(base_url=BASE_URL, api_key=api_key, timeout=timeout_s, max_retries=0)

    def generate_structured(
        self, messages: list[dict], schema: type[BaseModel], params: SamplingParams
    ) -> LLMResult:
        response_format = {
            "type": "json_schema",
            "json_schema": {"name": schema.__name__, "strict": True, "schema": to_strict_json_schema(schema)},
        }
        for attempt in range(self.retries + 1):
            start = time.perf_counter()
            try:
                r = self._client.chat.completions.create(
                    model=self.name,
                    messages=messages,
                    response_format=response_format,
                    temperature=params.temperature,
                    top_p=params.top_p,
                    max_tokens=params.max_tokens,
                )
            except RETRYABLE as e:
                error = e
            except APIStatusError as e:
                if e.status_code < 500:
                    raise LLMError(f"{e.status_code}: {e.message}") from e
                error = e
            else:
                return LLMResult(
                    raw_text=r.choices[0].message.content or "",
                    tokens_in=r.usage.prompt_tokens if r.usage else 0,
                    tokens_out=r.usage.completion_tokens if r.usage else 0,
                    latency_ms=int((time.perf_counter() - start) * 1000),
                    model=self.name,
                )
            if attempt < self.retries:
                time.sleep(2 ** attempt)  # 1 c, 2 c, ...
        raise LLMError(f"{type(error).__name__}: {error}") from error

    def chat(self, messages: list[dict], tools: list[dict] | None, params: SamplingParams,
             tool_choice: str = "auto") -> ChatResult:
        """Один крок агента: відповідь моделі з можливими tool calls (кейс 3)."""
        kwargs = {"tools": tools, "tool_choice": tool_choice} if tools else {}
        for attempt in range(self.retries + 1):
            start = time.perf_counter()
            try:
                r = self._client.chat.completions.create(
                    model=self.name, messages=messages, temperature=params.temperature, top_p=params.top_p,
                    max_tokens=params.max_tokens, **kwargs)
            except RETRYABLE as e:
                error = e
            except APIStatusError as e:
                if e.status_code < 500:
                    raise LLMError(f"{e.status_code}: {e.message}") from e
                error = e
            else:
                msg = r.choices[0].message
                calls = [ToolCall(c.id, c.function.name, c.function.arguments or "{}") for c in (msg.tool_calls or [])]
                return ChatResult(msg.content or "", calls, r.usage.prompt_tokens if r.usage else 0,
                                  r.usage.completion_tokens if r.usage else 0,
                                  int((time.perf_counter() - start) * 1000), model=self.name,
                                  cached_tokens=cached(r.usage))
            if attempt < self.retries:
                time.sleep(2 ** attempt)
        raise LLMError(f"{type(error).__name__}: {error}") from error

    async def achat(self, messages: list[dict], tools: list[dict] | None, params: SamplingParams,
                    tool_choice: str = "auto", on_token: Callable[[str], None] | None = None) -> ChatResult:
        """Асинхронний крок агента зі стрімом: текст іде в on_token по шматках (SSE), tool calls збираються
        з дельт. Повтор — лише поки клієнт ще нічого не отримав, інакше він побачив би текст двічі."""
        kwargs = {"tools": tools, "tool_choice": tool_choice} if tools else {}
        for attempt in range(self.retries + 1):
            start = time.perf_counter()
            content, calls, usage, ttft, sent = [], {}, None, None, False
            try:
                stream = await self._aclient.chat.completions.create(
                    model=self.name, messages=messages, temperature=params.temperature, top_p=params.top_p,
                    max_tokens=params.max_tokens, stream=True, stream_options={"include_usage": True}, **kwargs)
                async for chunk in stream:
                    if chunk.usage:
                        usage = chunk.usage
                    if not chunk.choices:
                        continue
                    delta = chunk.choices[0].delta
                    if delta.content:
                        if ttft is None:
                            ttft = int((time.perf_counter() - start) * 1000)
                        content.append(delta.content)
                        if on_token:
                            on_token(delta.content)
                            sent = True
                    for tc in delta.tool_calls or []:
                        c = calls.setdefault(tc.index, {"id": "", "name": "", "arguments": ""})
                        c["id"] = tc.id or c["id"]
                        if tc.function:
                            c["name"] += tc.function.name or ""
                            c["arguments"] += tc.function.arguments or ""
            except RETRYABLE as e:
                error = e
            except APIStatusError as e:
                if e.status_code < 500:
                    raise LLMError(f"{e.status_code}: {e.message}") from e
                error = e
            else:
                return ChatResult("".join(content),
                                  [ToolCall(c["id"], c["name"], c["arguments"] or "{}") for _, c in sorted(calls.items())],
                                  usage.prompt_tokens if usage else 0, usage.completion_tokens if usage else 0,
                                  int((time.perf_counter() - start) * 1000), ttft_ms=ttft, model=self.name,
                                  cached_tokens=cached(usage))
            if sent:
                break
            if attempt < self.retries:
                await asyncio.sleep(2 ** attempt)
        raise LLMError(f"{type(error).__name__}: {error}") from error
