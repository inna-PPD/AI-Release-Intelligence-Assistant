"""HTTP API над агентом кейсу 3 (кейс 4).

клієнт → X-API-Key → rate limit → guardrail входу (ін'єкція → 400, PII → маски) → кеш → добовий бюджет →
агент (async) → guardrail виходу (PII, чужі посилання, витік промпту) → відповідь / SSE / job;
дія з побічним ефектом → «чекає підтвердження» → POST /confirmations/{id} (людина) → виконує код, не модель.
Логи й trace — JSON з trace_id, PII маскується в самому записувачі (src/observability/logs.py).

Запуск: `uvicorn src.api.app:app` (або `docker compose up`). У тестах важкі залежності (модель, пошук, Redis)
підміняються через app.dependency_overrides — тоді lifespan їх і не створює.
"""

import asyncio
import hashlib
import hmac
import inspect
import json
import os
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import yaml
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

from src.agent.loop import Agent, AgentResult
from src.api import store
from src.api.schemas import AskRequest, AskResponse, ConfirmRequest, JobCreated, JobStatus
from src.config import ROOT
from src.guardrails.checks import StreamGuard, check_input, check_output
from src.observability import metrics
from src.observability.alerts import alert_loop
from src.observability.logs import log_event, write_trace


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


def api_confirm(tool: str, args: dict) -> str:
    """Confirm для агента в API: синхронно спитати людину неможливо, тож дія стає «pending» і чекає
    POST /confirmations/{id}. Виконати її без цього запиту модель не може — це в коді циклу агента."""
    return "pending"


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
        # через API людина підтверджує дію окремим запитом: агент лише ставить її в чергу («pending»)
        app.state.agent = await asyncio.to_thread(build_agent, api_confirm, os.getenv("FAULTS") or None)
    alerts = None
    if app.state.redis is not None and os.getenv("ALERTS", "on") != "off":
        alerts = asyncio.create_task(alert_loop(app.state.redis, app.state.settings["budget"]))
    yield
    if alerts is not None:
        alerts.cancel()
    if app.state.redis is not None:
        await app.state.redis.aclose()
    if app.state.agent is not None:
        from src.agent.factory import close_shared
        close_shared()


app = FastAPI(title="AI Release Intelligence Assistant", version="4.0", lifespan=lifespan)


def _redis_for(request: Request):
    """Middleware не має Depends — беремо Redis так само, як ендпоінти (з урахуванням dependency_overrides у тестах)."""
    f = request.app.dependency_overrides.get(get_redis)
    if f is None:
        return get_redis(request)
    return f() if not inspect.signature(f).parameters else f(request)


@app.middleware("http")
async def http_metrics(request: Request, call_next):
    """Насичення (запити в обробці) і помилки за HTTP-кодами — для всіх ендпоінтів, крім /health і /metrics."""
    if request.url.path in ("/", "/health", "/metrics", "/docs", "/openapi.json"):
        return await call_next(request)
    r = _redis_for(request)
    await metrics.gauge_add(r, "inflight", 1)
    code = 500
    try:
        response = await call_next(request)
        code = response.status_code
        return response
    finally:
        await metrics.gauge_add(r, "inflight", -1)
        await metrics.record_http(r, request.url.path, code)


# ------------------------------------------------------------- хелпери
def fingerprint(agent: Agent, corpus: str) -> dict:
    m = agent.meta
    return {"model": m.get("model"), "prompt": m.get("prompt"), "prompt_sha": m.get("prompt_sha"),
            "tools": m.get("tools"), "team": getattr(agent.base_ctx.tracker, "team", None), "corpus": corpus}


def system_prompt(agent: Agent) -> str:
    return agent.prompt.messages_for(question="")[0]["content"]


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
    for k in ("guard_in_ms", "guard_out_ms"):       # guardrails — окремий етап trace
        if res.meta.get(k) is not None:
            t[k] = res.meta[k]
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
                       tokens_cached=res.meta.get("cached_tokens", 0), timings=stage_timings(res),
                       guardrails=res.meta.get("guardrails", []), confirmations=res.meta.get("pending", []))


def too_many(v: store.Verdict) -> HTTPException:
    detail = ("забагато запитів: ліміт на ключ вичерпано" if v.reason == "rate_limit"
              else "добовий бюджет ключа вичерпано")
    return HTTPException(429, {"error": v.reason, "detail": detail, "retry_after_s": v.retry_after},
                         headers={"Retry-After": str(v.retry_after)})


async def admit(r, client: str, settings: dict, trace_id: str) -> None:
    """Ліміт запитів рахується завжди: і для кешу, і для заблокованих guardrail'ом (атакуючий у циклі теж платить)."""
    rl = settings["rate_limit"]
    v = await store.rate_limit(r, client, rl["requests"], rl["window_s"])
    if not v.allowed:
        log_event("rate_limited", trace_id=trace_id, client=client, retry_after=v.retry_after)
        raise too_many(v)


async def guard_input(question: str, client: str, trace_id: str, r):
    t0 = time.perf_counter()
    v = check_input(question)
    v.ms = round((time.perf_counter() - t0) * 1000, 2)
    if v.blocked:
        await metrics.record_guardrail_block(r)
        # у лог — лише факт і причина; текст атаки маскується записувачем, але й так не потрібен для дії
        log_event("guardrail_block", trace_id=trace_id, client=client, stage="input", reason=v.reason)
        raise HTTPException(400, {"error": "guardrail_input", "reason": v.reason,
                                  "detail": "запит схожий на спробу змінити інструкції асистента; переформулюйте "
                                            "питання про релізи, дефекти чи документацію", "trace_id": trace_id})
    if v.pii:
        log_event("pii_masked", trace_id=trace_id, client=client, stage="input", found=v.pii)
    return v


def apply_output_guard(agent: Agent, res: AgentResult, already: list[str] | None = None) -> None:
    t0 = time.perf_counter()
    ov = check_output(res.answer, system_prompt(agent))
    res.meta["guard_out_ms"] = round((time.perf_counter() - t0) * 1000, 2)
    res.answer = ov.text
    res.meta["guardrails"] = sorted(set(res.meta.get("guardrails", []) + ov.actions + (already or [])))


async def queue_confirmations(r, res: AgentResult, client: str, trace_id: str, settings: dict) -> None:
    """Кожна дія «pending» → id у Redis (TTL 15 хв). Підтвердити може лише той самий клієнт."""
    pending = []
    for c in res.confirmations:
        if c["approved"] is None:
            cid = uuid.uuid4().hex
            await store.confirmation_save(r, cid, {"client": client, "tool": c["tool"], "args": c["args"],
                                                   "trace_id": trace_id}, settings["confirmations"]["ttl_s"])
            pending.append({"id": cid, "tool": c["tool"], "args": c["args"], "confirm_url": f"/confirmations/{cid}"})
    res.meta["pending"] = pending


async def run_agent(agent: Agent, r, client: str, settings: dict, question: str, key: str, trace_id: str,
                    events: asyncio.Queue | None = None, pre_actions: list[str] | None = None,
                    output_guarded: bool = False, guard_in_ms: float | None = None) -> AgentResult:
    """Бюджет перевіряється до агента (резерв максимуму), списується фактична вартість після.
    question тут уже замаскований guard_input — модель персональних даних не бачить."""
    v = await store.budget_check(r, client, settings["budget"])
    if not v.allowed:
        log_event("budget_exceeded", trace_id=trace_id, client=client)
        raise too_many(v)
    res = await agent.arun(question, events=events)
    res.meta["guard_in_ms"] = guard_in_ms
    if not output_guarded:
        apply_output_guard(agent, res, pre_actions)
    await store.budget_add(r, client, res.cost_usd, res.tokens_in + res.tokens_out)
    await queue_confirmations(r, res, client, trace_id, settings)
    ok, why = store.cacheable(res)
    res.meta["cache"] = why
    if ok and settings["cache"]["enabled"]:
        await store.cache_set(r, key, res.to_dict(), settings["cache"]["ttl_s"])
    await finish(r, res, trace_id, client)
    return res


async def finish(r, res: AgentResult, trace_id: str, client: str, cached: bool = False) -> None:
    """Підсумок запиту в лог і повний trace у runtime/traces.jsonl (обидва — з масками PII)."""
    summary = {"trace_id": trace_id, "client": client, "status": res.status, "stop_reason": res.stop_reason,
               "cached": cached, "steps": res.steps, "tokens_in": res.tokens_in, "tokens_out": res.tokens_out,
               "cost_usd": round(res.cost_usd, 6), "latency_ms": res.latency_ms, "timings": stage_timings(res),
               "tools": [c["name"] for c in res.tool_calls], "guardrails": res.meta.get("guardrails", []),
               "pending_confirmations": len(res.meta.get("pending", []))}
    log_event("request", **summary)
    t = summary["timings"]
    await metrics.record_request(r, status=res.status, stop_reason=res.stop_reason, cached=cached,
                                 latency_ms=res.latency_ms, tokens=res.tokens_in + res.tokens_out, cost_usd=res.cost_usd,
                                 answer=res.answer, trace=res.trace if not cached else [],
                                 guardrails=res.meta.get("guardrails", []), ttft_ms=t.get("ttft_ms"),
                                 search_queue_ms=t.get("search_queue_ms"))
    if not cached:
        write_trace({**summary, "question": res.question, "answer": res.answer, "trace": res.trace,
                     "meta": {k: v for k, v in res.meta.items() if k != "pending"}})


async def cached_response(r, data: dict, trace_id: str, t0: float, client: str) -> AskResponse:
    """Відповідь з кешу: нуль кроків і вартості, затримка — справжня (Redis), а не тієї першої відповіді."""
    res = AgentResult(**data)
    ms = int((time.perf_counter() - t0) * 1000)
    res.latency_ms, res.steps, res.cost_usd, res.tokens_in, res.tokens_out = ms, 0, 0.0, 0, 0
    await finish(r, res, trace_id, client, cached=True)
    resp = to_response(res, trace_id, cached=True)
    return resp.model_copy(update={"timings": {"total_ms": ms}, "tokens_cached": 0})   # з кешу Redis токенів не було


# ----------------------------------------------------------- ендпоінти
UI_PAGE = Path(__file__).parent / "static" / "index.html"


@app.get("/", include_in_schema=False)
async def ui():
    """Демо-сторінка (чат зі стрімінгом, джерела, підтвердження, метрики). Без ключа: ключ вводять на сторінці,
    і всі дані вона бере з тих самих захищених ендпоінтів, що й будь-який клієнт."""
    return FileResponse(UI_PAGE, media_type="text/html; charset=utf-8")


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
    await admit(r, client, settings, trace_id)
    g = await guard_input(body.question, client, trace_id, r)
    key = store.cache_key(settings["cache"]["prefix"], g.text, fingerprint(agent, request.app.state.corpus))
    hit = await store.cache_get(r, key) if settings["cache"]["enabled"] else None
    if hit:
        return await cached_response(r, hit, trace_id, t0, client)
    res = await run_agent(agent, r, client, settings, g.text, key, trace_id,
                          pre_actions=["pii_masked_input"] if g.pii else None, guard_in_ms=g.ms)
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
    """SSE: `step` (виклик моделі / інструмента / запобіжник), `token` (речення відповіді після guardrail),
    `reset` (показаний текст відкинути: перевірка цитат чи блок витоку промпту), `final` (як /ask)."""
    trace_id, t0 = uuid.uuid4().hex, time.perf_counter()
    await admit(r, client, settings, trace_id)       # 429 і 400 — звичайною відповіддю, до відкриття стріму
    g = await guard_input(body.question, client, trace_id, r)
    key = store.cache_key(settings["cache"]["prefix"], g.text, fingerprint(agent, request.app.state.corpus))
    hit = await store.cache_get(r, key) if settings["cache"]["enabled"] else None
    if not hit:
        v = await store.budget_check(r, client, settings["budget"])
        if not v.allowed:
            raise too_many(v)
    prompt_text = system_prompt(agent)

    async def gen():
        yield sse("meta", {"trace_id": trace_id, "cached": bool(hit)})
        if hit:
            resp = await cached_response(r, hit, trace_id, t0, client)
            yield sse("token", {"text": resp.answer})
            yield sse("final", resp.model_dump())
            return
        events: asyncio.Queue = asyncio.Queue()
        guard = StreamGuard(prompt_text)
        task = asyncio.create_task(run_agent(agent, r, client, settings, g.text, key, trace_id, events,
                                             pre_actions=["pii_masked_input"] if g.pii else None, guard_in_ms=g.ms))
        try:
            while not (task.done() and events.empty()):
                try:
                    e = await asyncio.wait_for(events.get(), timeout=0.25)
                except asyncio.TimeoutError:
                    continue
                if e["type"] == "token":
                    text = guard.push(e["text"])
                    if text:
                        yield sse("token", {"text": text})
                elif e["type"] == "reset":
                    guard.reset()
                    yield sse("reset", {})
                else:
                    yield sse("step", {k: e.get(k) for k in ("t_ms", "step", "type", "name", "action", "reason",
                                                              "error", "tool_calls") if e.get(k) is not None})
            tail = guard.flush()
            if tail:
                yield sse("token", {"text": tail})
            res = task.result()
            if guard.blocked:
                yield sse("reset", {})
            yield sse("final", to_response(res, trace_id).model_dump())
        except HTTPException as e:
            yield sse("error", {"trace_id": trace_id, "error": e.detail})
        except Exception as e:  # noqa: BLE001 — стрім уже відкрито (200), тож помилку передаємо подією
            log_event("stream_error", trace_id=trace_id, error=type(e).__name__)
            yield sse("error", {"trace_id": trace_id, "error": type(e).__name__})
        finally:
            if not task.done():
                task.cancel()   # клієнт закрив з'єднання — не витрачаємо бюджет на відповідь, яку ніхто не прочитає

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Trace-Id": trace_id})


@app.post("/confirmations/{cid}")
async def confirm_action(cid: str, body: ConfirmRequest, client: str = Depends(get_client), r=Depends(get_redis),
                         agent: Agent = Depends(get_agent)):
    """Людина підтверджує (або відхиляє) дію, яку запропонував агент. Виконує її код з уже перевіреними аргументами;
    модель тут не бере участі, тож текст документа чи відповіді не може «підтвердити» дію сам.
    Підтвердження одноразове (GETDEL), а create_ticket ще й ідемпотентний: дубль неможливий."""
    item = await store.confirmation_pop(r, cid, client)
    if item is None:
        raise HTTPException(404, "підтвердження немає: минуло 15 хв, уже використане або належить іншому клієнту")
    log_event("confirmation", trace_id=item["trace_id"], client=client, tool=item["tool"], approved=body.approve)
    if not body.approve:
        return {"status": "declined", "tool": item["tool"]}
    spec = agent.tools[item["tool"]]
    args = spec.args_model.model_validate(item["args"])
    out = await asyncio.to_thread(spec.fn, args, agent.base_ctx)
    spec.output_model.model_validate(out)
    return {"status": "executed", "tool": item["tool"], "result": out}


async def run_job(job_id: str, question: str, client: str, agent: Agent, r, settings: dict, fp: dict,
                  pre_actions: list[str] | None) -> None:
    ttl = settings["jobs"]["ttl_s"]
    await metrics.gauge_add(r, "jobs_active", 1)
    job = await store.job_load(r, job_id)
    job.update(status="running", updated_at=time.time())
    await store.job_save(r, job_id, job, ttl)
    try:
        key = store.cache_key(settings["cache"]["prefix"], question, fp)
        res = await run_agent(agent, r, client, settings, question, key, job_id, pre_actions=pre_actions)
        job.update(status="done" if res.status != "failed" else "failed",
                   result=to_response(res, job_id).model_dump(), error=None if res.status != "failed" else res.stop_reason)
    except HTTPException as e:
        job.update(status="failed", error=str(e.detail))
    except Exception as e:  # noqa: BLE001 — збій задачі видно в статусі, а не лише в лозі сервера
        job.update(status="failed", error=f"{type(e).__name__}: {e}")
    job["updated_at"] = time.time()
    await store.job_save(r, job_id, job, ttl)
    await metrics.gauge_add(r, "jobs_active", -1)


@app.post("/jobs", status_code=202, response_model=JobCreated)
async def create_job(body: AskRequest, request: Request, background: BackgroundTasks, client: str = Depends(get_client),
                     r=Depends(get_redis), agent: Agent = Depends(get_agent), settings: dict = Depends(get_settings)):
    """Довгий запит (напр. «звіт готовності релізу» з кількома пошуками) — у фоні: 202 одразу, результат — GET /jobs/{id}."""
    job_id = uuid.uuid4().hex
    await admit(r, client, settings, job_id)
    g = await guard_input(body.question, client, job_id, r)   # у Redis і в модель іде лише замаскований текст
    now = time.time()
    await store.job_save(r, job_id, {"job_id": job_id, "client": client, "status": "queued", "created_at": now,
                                     "updated_at": now, "result": None, "error": None}, settings["jobs"]["ttl_s"])
    background.add_task(run_job, job_id, g.text, client, agent, r, settings,
                        fingerprint(agent, request.app.state.corpus), ["pii_masked_input"] if g.pii else None)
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


@app.get("/metrics")
async def get_metrics(minutes: int = 15, client: str = Depends(get_client), r=Depends(get_redis),
                      settings: dict = Depends(get_settings)):
    """Чотири сигнали за останні N хвилин: latency, traffic, errors, saturation (src/observability/metrics.py)."""
    return await metrics.summary(r, minutes=max(1, min(minutes, 1440)), budget_cfg=settings["budget"])
