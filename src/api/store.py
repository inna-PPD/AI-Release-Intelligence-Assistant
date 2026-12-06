"""Усе, що API тримає в Redis: кеш відповідей, rate limit, добовий бюджет, статуси фонових задач.

Redis, а не пам'ять процесу: лічильники й кеш спільні для кількох воркерів uvicorn і переживають перезапуск API.
"""

import hashlib
import json
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from redis.asyncio import Redis

from src.agent.loop import AgentResult

CACHEABLE_TOOLS = {"search_docs"}   # лише корпус: він версіонований (хеш у ключі), а трекер — «живі» дані


# ------------------------------------------------------------------ кеш
def normalize(question: str) -> str:
    """«Коли вийшов 1.5.2?» і «  коли вийшов 1.5.2 » — одне питання. Крапки всередині версій не чіпаємо."""
    q = re.sub(r"\s+", " ", question.strip().lower())
    return q.rstrip(" ?!.…")


def cache_key(prefix: str, question: str, fingerprint: dict) -> str:
    """Ключ = нормалізоване питання + усе, від чого залежить відповідь: модель, версії промпту й інструментів,
    команда (права доступу), версія корпусу. Змінили промпт — старі відповіді більше не знаходяться."""
    raw = json.dumps({"q": normalize(question), **fingerprint}, sort_keys=True, ensure_ascii=False)
    return prefix + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def cacheable(res: AgentResult) -> tuple[bool, str]:
    """Що НЕ кешуємо (і чому) — див. README, розділ «Що не можна кешувати»."""
    if res.status != "answered" or res.stop_reason != "answered":
        return False, "not_answered"           # помилки, часткові відповіді, «модель недоступна»
    if res.meta.get("faults"):
        return False, "faults"                 # відповідь під імітацією збою — не справжня
    if res.meta.get("fallback_model"):
        return False, "fallback"               # відповідь запасної моделі — тимчасова; основна повернеться
    if res.side_effects or res.confirmations:
        return False, "side_effect"            # повтор з кешу виглядав би як нова дія
    used = {c["name"] for c in res.tool_calls}
    if used - CACHEABLE_TOOLS:
        return False, "live_data"              # статус дефекту чи дата релізу можуть змінитись будь-якої хвилини
    if any(c["outcome"] != "ok" for c in res.tool_calls):
        return False, "tool_error"             # відповідь, зібрана в обхід збою інструмента
    return True, "ok"


async def cache_get(r: Redis, key: str) -> dict | None:
    raw = await r.get(key)
    return json.loads(raw) if raw else None


async def cache_set(r: Redis, key: str, value: dict, ttl_s: int) -> None:
    await r.set(key, json.dumps(value, ensure_ascii=False), ex=ttl_s)


# ------------------------------------------------------------ rate limit
@dataclass
class Verdict:
    allowed: bool
    retry_after: int = 0
    reason: str = ""
    remaining: int = 0


async def rate_limit(r: Redis, client: str, limit: int, window_s: int, now: float | None = None) -> Verdict:
    """Фіксоване вікно: INCR і EXPIRE в одній транзакції MULTI/EXEC. Окремими командами ключ без EXPIRE
    лишився б назавжди, якщо процес упаде між ними, — і клієнт був би заблокований навічно."""
    now = time.time() if now is None else now
    window = int(now // window_s)
    key = f"rl:{client}:{window}"
    async with r.pipeline(transaction=True) as pipe:
        pipe.incr(key)
        pipe.expire(key, window_s)
        count, _ = await pipe.execute()
    if count > limit:
        return Verdict(False, retry_after=max(1, int((window + 1) * window_s - now)), reason="rate_limit")
    return Verdict(True, remaining=limit - count)


# ---------------------------------------------------------------- бюджет
def _day(now: float) -> str:
    return datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")


def _seconds_to_midnight(now: float) -> int:
    t = datetime.fromtimestamp(now, timezone.utc)
    midnight = (t + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(1, int((midnight - t).total_seconds()))


async def budget_check(r: Redis, client: str, cfg: dict, now: float | None = None) -> Verdict:
    """Пускаємо запит, лише якщо навіть найдорожчий можливий запит (ліміти агента) не вийде за добовий бюджет.
    Так бюджет не перевищується і при 20 паралельних запитах, хоча ціну конкретного запиту знаємо лише після."""
    now = time.time() if now is None else now
    spent = await r.hgetall(f"budget:{client}:{_day(now)}")
    usd = float(spent.get(b"usd", spent.get("usd", 0)) or 0)
    tokens = int(float(spent.get(b"tokens", spent.get("tokens", 0)) or 0))
    if usd + cfg["reserve_usd"] > cfg["usd_per_day"] or tokens + cfg["reserve_tokens"] > cfg["tokens_per_day"]:
        return Verdict(False, retry_after=_seconds_to_midnight(now), reason="budget")
    return Verdict(True)


async def budget_add(r: Redis, client: str, usd: float, tokens: int, now: float | None = None) -> None:
    now = time.time() if now is None else now
    key = f"budget:{client}:{_day(now)}"
    async with r.pipeline(transaction=True) as pipe:
        pipe.hincrbyfloat(key, "usd", usd)
        pipe.hincrby(key, "tokens", tokens)
        pipe.expire(key, 2 * 86400)
        await pipe.execute()


# ------------------------------------------------------------------ jobs
async def job_save(r: Redis, job_id: str, data: dict, ttl_s: int) -> None:
    await r.set(f"job:{job_id}", json.dumps(data, ensure_ascii=False), ex=ttl_s)


async def job_load(r: Redis, job_id: str) -> dict | None:
    raw = await r.get(f"job:{job_id}")
    return json.loads(raw) if raw else None


# --------------------------------------------------------- підтвердження
async def confirmation_save(r: Redis, cid: str, data: dict, ttl_s: int) -> None:
    await r.set(f"confirm:{cid}", json.dumps(data, ensure_ascii=False), ex=ttl_s)


async def confirmation_pop(r: Redis, cid: str, client: str) -> dict | None:
    """Спершу перевіряємо власника (GET), і лише його запит забирає підтвердження (GETDEL — атомарно: два
    паралельні «так» не виконають дію двічі). Інакше чужий клієнт, вгадавши id, міг би видалити чуже підтвердження."""
    raw = await r.get(f"confirm:{cid}")
    if not raw or json.loads(raw)["client"] != client:
        return None
    raw = await r.getdel(f"confirm:{cid}")
    return json.loads(raw) if raw else None
