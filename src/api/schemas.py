"""Схеми вводу й виводу API. Невалідний запит FastAPI відхиляє з 422 ще до агента."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class AskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")   # зайве поле — 422, а не мовчки ігнорується (як StrictMCPServer)

    question: str = Field(min_length=3, max_length=2000, description="Питання українською чи англійською")

    @field_validator("question")
    @classmethod
    def not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("питання порожнє")
        return v


class Source(BaseModel):
    title: str
    section: str
    version: str | None = None
    date: str | None = None


class AskResponse(BaseModel):
    trace_id: str
    answer: str
    status: Literal["answered", "partial", "failed"]
    stop_reason: str
    sources: dict[str, Source] = {}
    cached: bool = False
    steps: int = 0
    cost_usd: float = 0.0
    latency_ms: int = 0
    tools: list[str] = []
    tokens_in: int = 0
    tokens_out: int = 0
    tokens_cached: int = 0           # з tokens_in — з кешу промптів провайдера
    timings: dict[str, float] = {}   # етапи з trace, мс: llm, tools, search_embed, search_vector, bm25, rerank, ttft…
    guardrails: list[str] = []       # що змінили guardrails: pii_masked_input, pii_masked, link_removed, prompt_leak_blocked
    confirmations: list[dict] = []   # дії, що чекають підтвердження людини: id, tool, args, confirm_url


class ConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approve: bool


class JobCreated(BaseModel):
    job_id: str
    status: Literal["queued"]
    status_url: str


class JobStatus(BaseModel):
    job_id: str
    status: Literal["queued", "running", "done", "failed", "lost"]
    created_at: float
    updated_at: float
    result: AskResponse | None = None
    error: str | None = None
