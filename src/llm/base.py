"""Спільний інтерфейс для всіх LLM: провайдерських і локальних.

Пайплайн працює лише через LLMClient, тому модель змінюється конфігом, а не кодом.
"""

from dataclasses import dataclass
from typing import Protocol

from pydantic import BaseModel


@dataclass
class SamplingParams:
    temperature: float = 0.0
    top_p: float = 1.0
    max_tokens: int = 1024


@dataclass
class LLMResult:
    raw_text: str       # що повернула модель — валідуємо вже в пайплайні
    tokens_in: int
    tokens_out: int
    latency_ms: int
    model: str


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str      # JSON-рядок від моделі — валідуємо в циклі агента


@dataclass
class ChatResult:
    content: str
    tool_calls: list[ToolCall]
    tokens_in: int
    tokens_out: int
    latency_ms: int
    ttft_ms: int | None = None   # час до першого токена тексту (лише стрім, кейс 4)
    model: str | None = None     # яка модель відповіла (після fallback — запасна)
    cached_tokens: int = 0       # з tokens_in — узяті з кешу промптів провайдера (дешевші)


class LLMError(Exception):
    """Модель недоступна після всіх повторів (мережа, timeout, 5xx)."""


class LLMClient(Protocol):
    name: str  # ідентифікатор моделі, напр. "openai/gpt-4o-mini"

    def generate_structured(
        self,
        messages: list[dict],
        schema: type[BaseModel],
        params: SamplingParams,
    ) -> LLMResult: ...
