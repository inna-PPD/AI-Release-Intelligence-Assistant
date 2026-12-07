"""API без мережі: модель — скриптована (FakeLLM з test_agent), Redis — fakeredis, підміна через dependency_overrides."""

import asyncio
import time

import fakeredis
import httpx
import pytest
from fastapi.testclient import TestClient

from src.api import store
from src.api.app import app, get_agent, get_redis, get_settings, load_api_config
from src.llm import ChatResult, LLMError
from tests.test_agent import call, final, make_agent

KEY = {"X-API-Key": "test-key"}
OTHER = {"X-API-Key": "other-key"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Повертає функцію: setup(script, **settings_overrides) → (client, agent, redis)."""
    monkeypatch.setenv("API_KEYS", "tester:test-key,other:other-key")
    from src.observability.logs import set_runtime_dir
    set_runtime_dir(tmp_path / "runtime")
    opened = []

    def setup(script, rate=None, budget=None, agent=None, **agent_kw):
        agent = agent or make_agent(tmp_path, script, **agent_kw)[0]
        redis = fakeredis.FakeAsyncRedis(decode_responses=True)
        settings = load_api_config()
        if rate:
            settings["rate_limit"].update(rate)
        if budget:
            settings["budget"].update(budget)
        app.dependency_overrides.update({get_agent: lambda: agent, get_redis: lambda: redis,
                                         get_settings: lambda: settings})
        client = TestClient(app)
        client.__enter__()
        opened.append(client)
        return client, agent, redis

    yield setup
    for c in opened:
        c.__exit__(None, None, None)
    app.dependency_overrides.clear()


def test_health_and_auth(env):
    client, _, _ = env([final()])
    assert client.get("/health").json()["status"] == "ok"
    assert client.post("/ask", json={"question": "Що в релізі 1.5.2?"}).status_code == 401
    assert client.post("/ask", json={"question": "Що в релізі 1.5.2?"}, headers={"X-API-Key": "wrong"}).status_code == 401


@pytest.mark.parametrize("body", [{}, {"question": ""}, {"question": "   "}, {"question": "x" * 2001},
                                  {"question": "Реліз 1.5.2?", "team": "finance"}, {"question": 42}])
def test_invalid_request_is_422_not_500(env, body):
    client, agent, _ = env([final()])
    r = client.post("/ask", json=body, headers=KEY)
    assert r.status_code == 422
    assert agent.llm.calls == []          # до моделі невалідний запит не доходить


def test_ask_then_cache_hit_for_normalized_question(env):
    client, agent, _ = env([final("Code freeze — 5 робочих днів.")])
    r1 = client.post("/ask", json={"question": "Скільки триває code freeze?"}, headers=KEY).json()
    r2 = client.post("/ask", json={"question": "  скільки   триває CODE freeze "}, headers=KEY).json()
    assert r1["cached"] is False and r2["cached"] is True and r2["tokens_cached"] == 0
    assert r2["answer"] == r1["answer"] and r1["trace_id"] != r2["trace_id"]
    assert len(agent.llm.calls) == 1      # друга відповідь — з кешу, модель не викликалась


def test_live_tracker_data_is_not_cached(env):
    client, agent, _ = env([call("get_release", {"version": "1.5.2"}), final("Реліз вийшов 2026-08-25.")])
    r1 = client.post("/ask", json={"question": "Коли вийшов 1.5.2?"}, headers=KEY).json()
    r2 = client.post("/ask", json={"question": "Коли вийшов 1.5.2?"}, headers=KEY).json()
    assert r1["tools"] == ["get_release"] and r1["cached"] is False
    assert r2["cached"] is False and len(agent.llm.calls) == 3   # другий запит знову пішов в агента


def test_model_down_is_503_and_not_cached(env):
    client, agent, _ = env([final()])

    def down(*a, **k):
        raise LLMError("APIConnectionError")
    agent.llm.chat = down
    r = client.post("/ask", json={"question": "Що нового в 1.6.0?"}, headers=KEY)
    assert r.status_code == 503 and r.headers["Retry-After"]
    assert r.json()["status"] == "failed"
    agent.llm.chat = lambda *a, **k: final("Тепер працює.")
    r = client.post("/ask", json={"question": "Що нового в 1.6.0?"}, headers=KEY).json()
    assert r["cached"] is False and r["answer"] == "Тепер працює."


def test_cache_key_depends_on_prompt_model_and_corpus():
    fp = {"model": "m", "prompt": "agent_system/v3", "prompt_sha": "a", "tools": "v3", "team": "procurement", "corpus": "c1"}
    base = store.cache_key("p:", "Питання?", fp)
    assert store.cache_key("p:", "  питання ", fp) == base
    for field, value in [("prompt_sha", "b"), ("model", "m2"), ("corpus", "c2"), ("team", "finance")]:
        assert store.cache_key("p:", "Питання?", {**fp, field: value}) != base
    assert store.normalize("Що в релізі 1.5.2?") == "що в релізі 1.5.2"


def test_rate_limit_429_with_retry_after(env):
    client, _, redis = env([final()], rate={"requests": 3, "window_s": 60})
    codes = [client.post("/ask", json={"question": f"Питання номер {i}"}, headers=KEY).status_code for i in range(4)]
    assert codes == [200, 200, 200, 429]
    r = client.post("/ask", json={"question": "Ще одне"}, headers=KEY)
    assert r.status_code == 429 and 1 <= int(r.headers["Retry-After"]) <= 60
    assert r.json()["detail"]["error"] == "rate_limit"
    # ліміт — на ключ: інший клієнт не постраждав
    assert client.post("/ask", json={"question": "Питання номер 0"}, headers=OTHER).status_code == 200


def test_rate_limit_counter_always_has_ttl():
    async def go():
        r = fakeredis.FakeAsyncRedis(decode_responses=True)
        now = 1_000_000.0
        for _ in range(3):
            await store.rate_limit(r, "c", 2, 60, now=now)
        key = f"rl:c:{int(now // 60)}"
        return await r.get(key), await r.ttl(key), await store.rate_limit(r, "c", 2, 60, now=now + 60)
    count, ttl, next_window = asyncio.run(go())
    assert count == "3" and 0 < ttl <= 60      # INCR і EXPIRE в одній транзакції — ключ не живе вічно
    assert next_window.allowed                  # нове вікно — новий лічильник


def test_daily_budget_429(env):
    client, _, redis = env([final("ok")], budget={"usd_per_day": 0.02, "reserve_usd": 0.01})
    asyncio.run(store.budget_add(redis, "tester", 0.015, 1000))
    r = client.post("/ask", json={"question": "Скільки коштує?"}, headers=KEY)
    assert r.status_code == 429 and r.json()["detail"]["error"] == "budget"
    assert int(r.headers["Retry-After"]) <= 86400


def test_budget_charged_with_real_cost(env):
    client, _, redis = env([final("ok")])
    r = client.post("/ask", json={"question": "Що таке UAT?"}, headers=KEY).json()
    spent = asyncio.run(redis.hgetall(f"budget:tester:{store._day(time.time())}"))
    assert float(spent["usd"]) == pytest.approx(r["cost_usd"], abs=1e-6) and int(spent["tokens"]) == 120


class StreamingLLM:
    """Як OpenRouterClient.achat: текст шматками через on_token."""
    name = "fake-stream"

    def __init__(self, text="Code freeze триває 5 днів [S1]."):
        self.text, self.calls = text, []

    async def achat(self, messages, tools, params, tool_choice="auto", on_token=None):
        self.calls.append(messages)
        for word in self.text.split(" "):
            await asyncio.sleep(0)
            if on_token:
                on_token(word + " ")
        return ChatResult(self.text, [], 100, 20, 5, ttft_ms=1)


def parse_sse(text: str) -> list[tuple[str, str]]:
    out = []
    for block in text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines())
        out.append((lines["event"], lines["data"]))
    return out


def test_sse_stream_tokens_then_final(env, tmp_path):
    agent, _ = make_agent(tmp_path, [final()])
    agent.llm = StreamingLLM()
    client, _, _ = env(None, agent=agent)
    with client.stream("POST", "/ask/stream", json={"question": "Скільки триває code freeze?"}, headers=KEY) as r:
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
        events = parse_sse(r.read().decode("utf-8"))
    kinds = [e for e, _ in events]
    assert kinds[0] == "meta" and kinds[-1] == "final"
    tokens = "".join(__import__("json").loads(d)["text"] for e, d in events if e == "token")
    assert tokens.strip() == "Code freeze триває 5 днів [S1]."
    assert "step" in kinds


def test_sse_respects_rate_limit_before_stream(env):
    client, _, _ = env([final()], rate={"requests": 1, "window_s": 60})
    client.post("/ask", json={"question": "Перше питання"}, headers=KEY)
    r = client.post("/ask/stream", json={"question": "Друге питання"}, headers=KEY)
    assert r.status_code == 429


def test_background_job_202_then_status(env):
    client, _, _ = env([final("Звіт готовності 1.6.0: ...")])
    r = client.post("/jobs", json={"question": "Підготуй звіт готовності релізу 1.6.0"}, headers=KEY)
    assert r.status_code == 202
    job_id = r.json()["job_id"]
    st = client.get(f"/jobs/{job_id}", headers=KEY).json()   # TestClient виконує BackgroundTasks після відповіді
    assert st["status"] == "done" and st["result"]["answer"].startswith("Звіт готовності")
    assert client.get(f"/jobs/{job_id}", headers=OTHER).status_code == 404   # чужу задачу не видно
    assert client.get("/jobs/nope", headers=KEY).status_code == 404


def test_job_lost_after_restart_is_reported(env):
    client, _, redis = env([final()])
    old = time.time() - 3600
    asyncio.run(store.job_save(redis, "j1", {"job_id": "j1", "client": "tester", "status": "running",
                                             "created_at": old, "updated_at": old, "result": None, "error": None}, 600))
    st = client.get("/jobs/j1", headers=KEY).json()
    assert st["status"] == "lost" and "ще раз" in st["error"]


def test_concurrent_requests_are_not_serialized(env, tmp_path):
    """Модель «думає» 0.3 с; 10 паралельних запитів мають зайняти ~0.3 с, а не 3 с (асинхронний клієнт)."""
    class SlowLLM(StreamingLLM):
        async def achat(self, *a, **k):
            await asyncio.sleep(0.3)
            return ChatResult("ok", [], 10, 2, 300)

    agent, _ = make_agent(tmp_path, [final()])
    agent.llm = SlowLLM()
    env(None, agent=agent, rate={"requests": 100})

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            t0 = time.perf_counter()
            rs = await asyncio.gather(*[c.post("/ask", json={"question": f"Питання {i}"}, headers=KEY) for i in range(10)])
            return time.perf_counter() - t0, [r.status_code for r in rs]
    elapsed, codes = asyncio.run(go())
    assert codes == [200] * 10
    assert elapsed < 1.5


def test_ui_page_served_without_key_and_has_no_secrets(env):
    """Сторінка відкривається без ключа (ключ вводять на ній), але дані — лише через захищені ендпоінти."""
    client, _, _ = env([final("ok")])
    r = client.get("/")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert "/ask/stream" in r.text and "X-API-Key" in r.text and KEY["X-API-Key"] not in r.text
    assert client.get("/metrics").status_code == 401
