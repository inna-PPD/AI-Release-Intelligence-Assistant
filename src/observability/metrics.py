"""Метрики за чотирма «золотими сигналами» (кейс 4, крок 4) — у Redis, по хвилинах.

- затримка: заміри e2e (p50 / p95 / p99), TTFT, час черги до пошуку;
- трафік: запити за хвилину, кеш-хіти, токени, $;
- помилки: 5xx, модель недоступна (llm_error), 429 провайдера, блоки guardrails, частка «не знаю», partial;
- насичення: запити в обробці зараз, активні фонові задачі, 429 нашого rate limit, використаний бюджет клієнтів.

Redis, а не пам'ять процесу: з кількома воркерами uvicorn кожен бачив би лише свою частину трафіку.
"""

import json
import re
import time
from functools import lru_cache

import yaml
from redis.asyncio import Redis

from src.config import ROOT


@lru_cache(maxsize=1)
def config() -> dict:
    return yaml.safe_load((ROOT / "config" / "observability.yaml").read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def _dont_know_re() -> re.Pattern:
    return re.compile("|".join(config()["dont_know_patterns"]), re.IGNORECASE)


def is_dont_know(answer: str, status: str) -> bool:
    return status == "answered" and bool(_dont_know_re().search(answer or ""))


def _bucket(now: float) -> int:
    return int(now // config()["metrics"]["bucket_s"])


async def incr(r: Redis, counts: dict[str, float], now: float | None = None, latency_ms: float | None = None,
               extra_samples: dict[str, float] | None = None) -> None:
    now = time.time() if now is None else now
    m = config()["metrics"]
    b = _bucket(now)
    key = f"metrics:{b}"
    async with r.pipeline(transaction=True) as pipe:
        for name, v in counts.items():
            if v:
                pipe.hincrbyfloat(key, name, v)
        pipe.expire(key, m["retention_s"])
        for name, v in ({"latency_ms": latency_ms} | (extra_samples or {})).items():
            if v is not None:
                lkey = f"metrics:{name}:{b}"
                pipe.lpush(lkey, v)
                pipe.ltrim(lkey, 0, m["latency_samples"] - 1)
                pipe.expire(lkey, m["retention_s"])
        await pipe.execute()


async def gauge_add(r: Redis, name: str, delta: int) -> None:
    await r.incrby(f"gauge:{name}", delta)


async def record_request(r: Redis, *, status: str, stop_reason: str, cached: bool, latency_ms: float,
                         tokens: int, cost_usd: float, answer: str, trace: list[dict], guardrails: list[str],
                         ttft_ms: float | None = None, search_queue_ms: float | None = None,
                         now: float | None = None) -> None:
    llm_errors = [e.get("error", "") for e in trace if e.get("type") == "llm" and e.get("error")]
    counts = {
        "requests": 1, "cache_hits": int(cached), "tokens": tokens, "cost_usd": cost_usd,
        "status_partial": int(status == "partial"), "status_failed": int(status == "failed"),
        "llm_error": int(stop_reason == "llm_error"),
        "provider_429": sum(1 for e in llm_errors if "429" in e or "RateLimit" in e),
        "dont_know": int(is_dont_know(answer, status)),
        "guardrail_output": int(bool(set(guardrails) - {"pii_masked_input"})),
        "pii_masked": int(any(g.startswith("pii") for g in guardrails)),
        "fallback_used": int(any(e.get("type") == "llm" and e.get("fallback") for e in trace)),
    }
    await incr(r, counts, now, latency_ms, {"ttft_ms": ttft_ms, "search_queue_ms": search_queue_ms})


async def record_http(r: Redis, path: str, code: int, now: float | None = None) -> None:
    counts = {"http_total": 1, f"http_{code // 100}xx": 1}
    if code in (400, 429, 503):
        counts[f"http_{code}"] = 1
    await incr(r, counts, now)


async def record_guardrail_block(r: Redis, now: float | None = None) -> None:
    await incr(r, {"guardrail_input_block": 1}, now)


def _pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    v = sorted(values)
    k = (len(v) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return round(v[lo] + (v[hi] - v[lo]) * (k - lo), 1)


async def summary(r: Redis, minutes: int = 15, now: float | None = None, budget_cfg: dict | None = None) -> dict:
    """Зведення за останні N хвилин — те, що повертає GET /metrics і що перевіряють алерти."""
    now = time.time() if now is None else now
    b0 = _bucket(now)
    buckets = range(b0 - minutes + 1, b0 + 1)
    c: dict[str, float] = {}
    samples: dict[str, list[float]] = {"latency_ms": [], "ttft_ms": [], "search_queue_ms": []}
    for b in buckets:
        for k, v in (await r.hgetall(f"metrics:{b}")).items():
            k = k.decode() if isinstance(k, bytes) else k
            c[k] = c.get(k, 0) + float(v)
        for name in samples:
            samples[name] += [float(x) for x in await r.lrange(f"metrics:{name}:{b}", 0, -1)]
    req = c.get("requests", 0)

    def share(k):
        return round(c.get(k, 0) / req, 3) if req else 0.0

    budget = {}
    if budget_cfg:
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        async for key in r.scan_iter(match=f"budget:*:{day}"):
            key = key.decode() if isinstance(key, bytes) else key
            client = key.split(":")[1]
            spent = await r.hgetall(key)
            usd = float(spent.get("usd", spent.get(b"usd", 0)) or 0)
            tok = float(spent.get("tokens", spent.get(b"tokens", 0)) or 0)
            budget[client] = round(max(usd / budget_cfg["usd_per_day"], tok / budget_cfg["tokens_per_day"]), 3)
    gauges = {}
    for g in ("inflight", "jobs_active"):
        gauges[g] = int(await r.get(f"gauge:{g}") or 0)
    return {
        "window_min": minutes,
        "latency": {"e2e_p50_ms": _pct(samples["latency_ms"], .5), "e2e_p95_ms": _pct(samples["latency_ms"], .95),
                    "e2e_p99_ms": _pct(samples["latency_ms"], .99), "ttft_p50_ms": _pct(samples["ttft_ms"], .5),
                    "ttft_p95_ms": _pct(samples["ttft_ms"], .95)},
        "traffic": {"requests": int(req), "per_min": round(req / minutes, 2), "cache_hit_rate": share("cache_hits"),
                    "tokens": int(c.get("tokens", 0)), "cost_usd": round(c.get("cost_usd", 0), 5),
                    "http_total": int(c.get("http_total", 0))},
        "errors": {"http_5xx": int(c.get("http_5xx", 0)), "http_503": int(c.get("http_503", 0)),
                   "llm_error": int(c.get("llm_error", 0)), "llm_error_rate": share("llm_error"),
                   "provider_429": int(c.get("provider_429", 0)),
                   "guardrail_input_blocks": int(c.get("guardrail_input_block", 0)),
                   "guardrail_output_actions": int(c.get("guardrail_output", 0)),
                   "dont_know_rate": share("dont_know"), "partial_rate": share("status_partial"),
                   "fallback_used": int(c.get("fallback_used", 0)),
                   # основна модель не відповіла: або відповіла запасна, або ніхто (llm_error)
                   "primary_failure_rate": round((c.get("llm_error", 0) + c.get("fallback_used", 0)) / req, 3)
                   if req else 0.0},
        "saturation": {"inflight": gauges["inflight"], "jobs_active": gauges["jobs_active"],
                       "rate_limited_429": int(c.get("http_429", 0)),
                       "search_queue_p95_ms": _pct(samples["search_queue_ms"], .95),
                       "budget_used_pct": budget},
    }


def to_json(s: dict) -> str:
    return json.dumps(s, ensure_ascii=False)
