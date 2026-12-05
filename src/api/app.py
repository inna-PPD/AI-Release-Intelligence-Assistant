"""HTTP API над агентом кейсу 3 (кейс 4, крок 1).

клієнт → X-API-Key → rate limit (Redis) → добовий бюджет (Redis) → кеш (Redis) → агент (async) → відповідь / SSE / job

Запуск: `uvicorn src.api.app:app` (або `docker compose up`). У тестах важкі залежності (модель, пошук, Redis)
підміняються через app.dependency_overrides — тоді lifespan їх і не створює.
"""

import asyncio
import hashlib
import hmac
import json
import os
import time
import uuid
from contextlib import asynccontextmanager

import yaml
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from src.agent.loop import Agent, AgentResult
from src.api import store
from src.api.schemas import AskRequest, AskResponse, JobCreated, JobStatus
from src.config import ROOT


def load_api_config() -> dict:
    """API_CONFIG — інший файл налаштувань (бенчмарк: config/api_bench.yaml без кешу й з високими лімітами)."""
    return yaml.safe_load((ROOT / os.getenv("API_CONFIG", "config/api.yaml")).read_text(encoding="utf-8"))


def parse_api_keys(raw: str | None) -> dict[str, str]:
    """API_KEYS=demo:ключ1,bench:ключ2 → {ключ: ім'я клієнта}. Ім'я йде в лічильники й логи, сам ключ — ніколи."""
    keys = {}
    for item in filter(None, (s.strip() for s in (raw or "").split(","))):
        name, _, key = item.partition(":")
        if not key:
            raise ValueError("API_KEYS: очікується формат ім'я:ключ через кому")
        keys[key] = name
    return keys


def corpus_version() -> str:
    """Хеш чанків корпусу: перебудували індекс — кеш відповідей автоматично «скидається» (новий ключ)."""
    path = ROOT / "data" / "processed" / "chunks.jsonl"
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12] if path.exists() else "none"


# ---------------------------------------------------------- залежності
def get_agent(request: Request) -> Agent:
    return request.app.state.agent


def get_redis(request: Request):
    return request.app.state.redis


def get_settings(request: Request) -> dict:
    return request.app.state.settings


def get_client(request: Request, x_api_key: str | None = Header(default=None)) -> str:
    keys: dict[str, str] = request.app.state.api_keys
    for key, name in keys.items():
        if x_api_key and hmac.compare_digest(x_api_key, key):   # порівняння за сталий час
            return name
    raise HTTPException(401, "потрібен заголовок X-API-Key з дійсним ключем", headers={"WWW-Authenticate": "ApiKey"})


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Усе дороге створюється один раз на процес: асинхронний клієнт моделі (усередині агента), моделі пошуку,
    підпроцес MCP-сервера, пул з'єднань Redis."""
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    app.state.settings = load_api_config()
    app.state.api_keys = parse_api_keys(os.getenv("API_KEYS"))
    app.state.corpus = corpus_version()
    app.state.redis = app.state.agent = None
    if get_redis not in app.dependency_overrides:
        url = os.getenv("REDIS_URL", "redis://localhost:6379/0")
        if url == "memory://":
            # лише для локального запуску без Docker: Redis у пам'яті процесу (лічильники не спільні між воркерами)
            import fakeredis
            app.state.redis = fakeredis.FakeAsyncRedis(decode_responses=True)
        else:
            from redis.asyncio import Redis
            app.state.redis = Redis.from_url(url, decode_responses=True)
    if get_agent not in app.dependency_overrides:
        from src.agent.factory import build_agent
        # підтвердження людини для create_ticket через API — крок 3; без нього дія відхиляється (DECLINED)
        app.state.agent = await asyncio.to_thread(build_agent, None, os.getenv("FAULTS") or None)
    yield
    if app.state.redis is not None:
        await app.state.redis.aclose()
    if app.state.agent is not None:
        from src.agent.factory import close_shared
        close_shared()


app = FastAPI(title="AI Release Intelligence Assistant", version="4.0", lifespan=lifespan)


# ------------------------------------------------------------- хелпери
def fingerprint(agent: Agent, corpus: str) -> dict:
    m = agent.meta
    return {"model": m.get("model"), "prompt": m.get("prompt"), "prompt_sha": m.get("prompt_sha"),
            "tools": m.get("tools"), "team": getattr(agent.base_ctx.tracker, "team", None), "corpus": corpus}


def stage_timings(res: AgentResult) -> dict[str, float]:
    """Розклад затримки за trace: де саме пішов час (модель, інструменти, етапи пошуку)."""
    t: dict[str, float] = {}

    def add(k, v):
        if v is not None:
            t[k] = round(t.get(k, 0) + v, 1)
    for e in res.trace:
        if e["type"] == "llm" and "latency_ms" in e:
            add("llm_ms", e["latency_ms"])
            t["llm_calls"] = t.get("llm_calls", 0) + 1
        elif e["type"] == "tool" and e.get("ok"):
            add("tools_ms", e.get("latency_ms"))
            for k, v in (e.get("stages") or {}).items():
                if k.endswith("_ms"):
                    add("search_" + k, v)
    if res.meta.get("ttft_ms") is not None:
        t["ttft_ms"] = res.meta["ttft_ms"]
    t["total_ms"] = res.latency_ms
    return t


def to_response(res: AgentResult, trace_id: str, cached: bool = False) -> AskResponse:
    return AskResponse(trace_id=trace_id, answer=res.answer, status=res.status, stop_reason=res.stop_reason,
                       sources={k: {f: v.get(f) for f in ("title", "section", "version", "date")}
                                for k, v in res.sources.items()},
                       cached=cached, steps=res.steps, cost_usd=round(res.cost_usd, 6), latency_ms=res.latency_ms,
                       tools=[c["name"] for c in res.tool_calls], tokens_in=res.tokens_in, tokens_out=res.tokens_out,
                       tokens_cached=res.meta.get("cached_tokens", 0),
                       timings=stage_timings(res))


def too_many(v: store.Verdict) -> HTTPException:
    detail = ("забагато запитів: ліміт на ключ вичерпано" if v.reason == "rate_limit"
              else "добовий бюджет ключа вичерпано")
    return HTTPException(429, {"error": v.reason, "detail": detail, "retry_after_s": v.retry_after},
                         headers={"Retry-After": str(v.retry_after)})


async def admit(r, client: str, settings: dict) -> None:
    """Ліміт запитів рахується завжди (і для кешу: захист від клієнта, що в циклі шле те саме)."""
    rl = settings["rate_limit"]
    v = await store.rate_limit(r, client, rl["requests"], rl["window_s"])
    if not v.allowed:
        raise too_many(v)


async def run_agent(agent: Agent, r, client: str, settings: dict, question: str, key: str,
                    events: asyncio.Queue | None = None) -> AgentResult:
    """Бюджет перевіряється до агента (резерв максимуму), списується фактична вартість після."""
    v = await store.budget_check(r, client, settings["budget"])
    if not v.allowed:
        raise too_many(v)
    res = await agent.arun(question, events=events)
    await store.budget_add(r, client, res.cost_usd, res.tokens_in + res.tokens_out)
    ok, why = store.cacheable(res)
    res.meta["cache"] = why
    if ok and settings["cache"]["enabled"]:
        await store.cache_set(r, key, res.to_dict(), settings["cache"]["ttl_s"])
    return res


def cached_response(data: dict, trace_id: str, t0: float) -> AskResponse:
    """Відповідь з кешу: нуль кроків і вартості, затримка — справжня (Redis), а не тієї першої відповіді."""
    res = AgentResult(**data)
    resp = to_response(res, trace_id, cached=True)
    ms = int((time.perf_counter() - t0) * 1000)
    return resp.model_copy(update={"steps": 0, "cost_usd": 0.0, "tokens_in": 0, "tokens_out": 0, "latency_ms": ms,
                                   "timings": {"total_ms": ms}})


# ----------------------------------------------------------- ендпоінти
@app.get("/health")
async def health(request: Request, r=Depends(get_redis), agent: Agent = Depends(get_agent)):
    try:
        redis_ok = bool(await r.ping())
    except Exception:  # noqa: BLE001 — health не падає, а каже, що зламано
        redis_ok = False
    body = {"status": "ok" if redis_ok and agent is not None else "degraded", "redis": redis_ok,
            "agent": agent is not None, "corpus": request.app.state.corpus}
    return JSONResponse(body, status_code=200 if body["status"] == "ok" else 503)


@app.post("/ask", response_model=AskResponse)
async def ask(body: AskRequest, request: Request, client: str = Depends(get_client), r=Depends(get_redis),
              agent: Agent = Depends(get_agent), settings: dict = Depends(get_settings)):
    trace_id, t0 = uuid.uuid4().hex, time.perf_counter()
    await admit(r, client, settings)
    key = store.cache_key(settings["cache"]["prefix"], body.question, fingerprint(agent, request.app.state.corpus))
    hit = await store.cache_get(r, key) if settings["cache"]["enabled"] else None
    if hit:
        return cached_response(hit, trace_id, t0)
    res = await run_agent(agent, r, client, settings, body.question, key)
    resp = to_response(res, trace_id)
    if res.status == "failed":
        # модель недоступна: чесне «спробуйте пізніше» з кодом 503, а не 500 і не вигадана відповідь
        return JSONResponse(resp.model_dump(), status_code=503, headers={"Retry-After": "30"})
    return resp


def sse(event: str, data) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@app.post("/ask/stream")
async def ask_stream(body: AskRequest, request: Request, client: str = Depends(get_client), r=Depends(get_redis),
                     agent: Agent = Depends(get_agent), settings: dict = Depends(get_settings)):
    """SSE: `step` (виклик моделі / інструмента / запобіжник), `token` (шматок відповіді), `reset` (відповідь
    переписується після перевірки цитат), `final` (повна відповідь з джерелами, як у /ask)."""
    trace_id, t0 = uuid.uuid4().hex, time.perf_counter()
    await admit(r, client, settings)       # 429 віддаємо звичайною відповіддю, до відкриття стріму
    key = store.cache_key(settings["cache"]["prefix"], body.question, fingerprint(agent, request.app.state.corpus))
    hit = await store.cache_get(r, key) if settings["cache"]["enabled"] else None
    if not hit:
        v = await store.budget_check(r, client, settings["budget"])
        if not v.allowed:
            raise too_many(v)

    async def gen():
        yield sse("meta", {"trace_id": trace_id, "cached": bool(hit)})
        if hit:
            resp = cached_response(hit, trace_id, t0)
            yield sse("token", {"text": resp.answer})
            yield sse("final", resp.model_dump())
            return
        events: asyncio.Queue = asyncio.Queue()
        task = asyncio.create_task(run_agent(agent, r, client, settings, body.question, key, events))
        try:
            while not (task.done() and events.empty()):
                try:
                    e = await asyncio.wait_for(events.get(), timeout=0.25)
                except asyncio.TimeoutError:
                    continue
                if e["type"] == "token":
                    yield sse("token", {"text": e["text"]})
                elif e["type"] == "reset":
                    yield sse("reset", {})
                else:
                    yield sse("step", {k: e.get(k) for k in ("t_ms", "step", "type", "name", "action", "reason",
                                                              "error", "tool_calls") if e.get(k) is not None})
            res = task.result()
            yield sse("final", to_response(res, trace_id).model_dump())
        except Exception as e:  # noqa: BLE001 — стрім уже відкрито (200), тож помилку передаємо подією
            yield sse("error", {"trace_id": trace_id, "error": type(e).__name__})
        finally:
            if not task.done():
                task.cancel()   # клієнт закрив з'єднання — не витрачаємо бюджет на відповідь, яку ніхто не прочитає

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Trace-Id": trace_id})


async def run_job(job_id: str, question: str, client: str, agent: Agent, r, settings: dict, fp: dict) -> None:
    ttl = settings["jobs"]["ttl_s"]
    job = await store.job_load(r, job_id)
    job.update(status="running", updated_at=time.time())
    await store.job_save(r, job_id, job, ttl)
    try:
        key = store.cache_key(settings["cache"]["prefix"], question, fp)
        res = await run_agent(agent, r, client, settings, question, key)
        job.update(status="done" if res.status != "failed" else "failed",
                   result=to_response(res, job_id).model_dump(), error=None if res.status != "failed" else res.stop_reason)
    except HTTPException as e:
        job.update(status="failed", error=str(e.detail))
    except Exception as e:  # noqa: BLE001 — збій задачі видно в статусі, а не лише в лозі сервера
        job.update(status="failed", error=f"{type(e).__name__}: {e}")
    job["updated_at"] = time.time()
    await store.job_save(r, job_id, job, ttl)


@app.post("/jobs", status_code=202, response_model=JobCreated)
async def create_job(body: AskRequest, request: Request, background: BackgroundTasks, client: str = Depends(get_client),
                     r=Depends(get_redis), agent: Agent = Depends(get_agent), settings: dict = Depends(get_settings)):
    """Довгий запит (напр. «звіт готовності релізу» з кількома пошуками) — у фоні: 202 одразу, результат — GET /jobs/{id}."""
    await admit(r, client, settings)
    job_id = uuid.uuid4().hex
    now = time.time()
    await store.job_save(r, job_id, {"job_id": job_id, "client": client, "status": "queued", "created_at": now,
                                     "updated_at": now, "result": None, "error": None}, settings["jobs"]["ttl_s"])
    background.add_task(run_job, job_id, body.question, client, agent, r, settings,
                        fingerprint(agent, request.app.state.corpus))
    return JobCreated(job_id=job_id, status="queued", status_url=f"/jobs/{job_id}")


@app.get("/jobs/{job_id}", response_model=JobStatus)
async def get_job(job_id: str, client: str = Depends(get_client), r=Depends(get_redis),
                  settings: dict = Depends(get_settings)):
    job = await store.job_load(r, job_id)
    if job is None or job["client"] != client:
        raise HTTPException(404, "задачі немає (або вона іншого клієнта, або минув TTL)")   # не підказуємо, що id існує
    if job["status"] in ("queued", "running") and time.time() - job["updated_at"] > settings["jobs"]["stale_after_s"]:
        # BackgroundTasks живуть у процесі API: після перезапуску задача зникла, а статус лишився — кажемо чесно
        job.update(status="lost", error="сервер перезапускався під час виконання; надішліть запит ще раз")
    return JobStatus(**{k: v for k, v in job.items() if k != "client"})
