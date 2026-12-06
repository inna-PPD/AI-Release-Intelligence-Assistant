"""Алерти, що вимагають дії (кейс 4, крок 4). Правила — config/observability.yaml → alerts.rules.

Перевірка — фоновою задачею в lifespan API кожні 30 с за зведенням метрик з Redis. Спрацювання: рядок у лог
рівня ERROR (event=alert, з умовою й runbook) + POST на ALERT_WEBHOOK_URL, якщо задано. Cooldown — SET NX EX у
Redis: кілька воркерів не надішлють той самий алерт кілька разів.
"""

import asyncio
import logging
import os

import httpx
from redis.asyncio import Redis

from src.observability.logs import log_event
from src.observability.metrics import config, summary


def evaluate(rule: dict, s: dict) -> tuple[bool, dict]:
    """→ (спрацював?, факти для повідомлення). Чиста функція — її й тестуємо."""
    if rule["name"] == "provider_errors":
        # рахуємо збої ОСНОВНОЇ моделі: з fallback користувачі можуть нічого не помітити, але запасна модель
        # слабша й в іншого провайдера — людина має знати, що працюємо в аварійному режимі
        req = s["traffic"]["requests"]
        rate = s["errors"].get("primary_failure_rate", s["errors"]["llm_error_rate"])
        fired = req >= rule["min_requests"] and rate >= rule["threshold"]
        return fired, {"requests": req, "primary_failure_rate": rate, "llm_error_rate": s["errors"]["llm_error_rate"],
                       "fallback_used": s["errors"].get("fallback_used", 0), "provider_429": s["errors"]["provider_429"]}
    if rule["name"] == "budget_usage":
        over = {c: p for c, p in s["saturation"]["budget_used_pct"].items() if p >= rule["threshold"]}
        return bool(over), {"clients": over}
    raise ValueError(f"невідоме правило {rule['name']}")


async def check_alerts(r: Redis, budget_cfg: dict, notify=None) -> list[dict]:
    fired = []
    for rule in config()["alerts"]["rules"]:
        s = await summary(r, minutes=rule.get("window_min", 5), budget_cfg=budget_cfg)
        ok, facts = evaluate(rule, s)
        if not ok:
            continue
        # cooldown: лише перший воркер, що поставив ключ, надсилає алерт
        if not await r.set(f"alert:cooldown:{rule['name']}", "1", nx=True, ex=rule["cooldown_min"] * 60):
            continue
        alert = {"alert": rule["name"], "severity": rule["severity"], "condition": rule["condition"],
                 "facts": facts, "runbook": rule["runbook"]}
        log_event("alert", level=logging.ERROR, **alert)
        await (notify or send_webhook)(alert)
        fired.append(alert)
    return fired


async def send_webhook(alert: dict) -> None:
    url = os.getenv(config()["notify"]["webhook_env"])
    if not url:
        return
    text = (f"🚨 [{alert['severity']}] {alert['alert']}: {alert['condition']}\nФакти: {alert['facts']}\n"
            f"Що робити: {alert['runbook']}")
    try:
        async with httpx.AsyncClient(timeout=5) as c:
            await c.post(url, json={"text": text})
    except httpx.HTTPError as e:   # алерт про алерт не шлемо, але в лог — обов'язково
        log_event("alert_delivery_failed", level=logging.ERROR, alert=alert["alert"], error=type(e).__name__)


async def alert_loop(r: Redis, budget_cfg: dict) -> None:
    every = config()["alerts"]["check_every_s"]
    while True:
        try:
            await check_alerts(r, budget_cfg)
        except Exception as e:  # noqa: BLE001 — збій перевірки алертів не валить API
            log_event("alert_check_failed", level=logging.ERROR, error=type(e).__name__)
        await asyncio.sleep(every)
