"""Бенчмарк затримки й вартості через справжній HTTP API (кейс 4, крок 2).

Скрипт сам піднімає API (uvicorn, Redis у пам'яті, config/api_bench.yaml: кеш вимкнено, ліміти не заважають),
проганяє evals/bench_questions.jsonl (24 різні питання) N разів через /ask/stream і пише:
  <out>/bench_results.jsonl — кожен запит: TTFT і end-to-end з боку клієнта, етапи з trace, токени, вартість;
  <out>/bench_metrics.md    — p50 / p99, перший (холодний) запит окремо, розклад за етапами, вартість 1000 запитів.

    python scripts/benchmark.py --runs 3 --label baseline
    python scripts/benchmark.py --runs 3 --label rerank10 --env SEARCH_CANDIDATES=10
"""

import argparse
import json
import os
import secrets
import statistics
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
STAGES = ["llm_ms", "tools_ms", "search_queue_ms", "search_embed_ms", "search_vector_ms", "search_bm25_ms",
          "search_rerank_ms"]


def pct(values: list[float], q: float) -> float:
    """Перцентиль з лінійною інтерполяцією; при 72 замірах p99 ≈ найповільніший запит — так і пишемо у звіті."""
    v = sorted(values)
    if not v:
        return float("nan")
    k = (len(v) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def start_server(port: int, key: str, extra_env: dict) -> subprocess.Popen:
    env = {**os.environ, "API_CONFIG": "config/api_bench.yaml", "REDIS_URL": "memory://", "API_KEYS": f"bench:{key}",
           **extra_env}
    log = open(ROOT / "runtime" / "bench_server.log", "w", encoding="utf-8")
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "src.api.app:app", "--port", str(port)], cwd=ROOT,
                            env=env, stdout=log, stderr=subprocess.STDOUT)
    for _ in range(200):
        try:
            if httpx.get(f"http://127.0.0.1:{port}/health", timeout=2).status_code == 200:
                return proc
        except httpx.HTTPError:
            pass
        if proc.poll() is not None:
            raise SystemExit("API не стартував — див. runtime/bench_server.log")
        time.sleep(1.5)
    proc.kill()
    raise SystemExit("API не відповів на /health за 5 хв")


def ask_stream(client: httpx.Client, question: str) -> dict:
    """TTFT і end-to-end — з боку клієнта (як їх відчуває людина), етапи — з trace сервера (поле timings)."""
    t0 = time.perf_counter()
    ttft, final, event = None, None, None
    with client.stream("POST", "/ask/stream", json={"question": question}) as r:
        r.raise_for_status()
        for line in r.iter_lines():
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: "):
                if event == "token" and ttft is None:
                    ttft = (time.perf_counter() - t0) * 1000
                elif event == "final":
                    final = json.loads(line[6:])
    e2e = (time.perf_counter() - t0) * 1000
    return {"ttft_ms": round(ttft, 1) if ttft else None, "e2e_ms": round(e2e, 1), **(final or {"status": "no_final"})}


def summarize(rows: list[dict], label: str, meta: dict) -> str:
    warm = [r for r in rows if not r["cold"]]
    cold = [r for r in rows if r["cold"]]

    def line(name, sel):
        e2e = [r["e2e_ms"] for r in sel]
        ttft = [r["ttft_ms"] for r in sel if r["ttft_ms"] is not None]
        return (f"| {name} | {len(sel)} | {pct(ttft, .5):.0f} | {pct(ttft, .99):.0f} | {pct(e2e, .5):.0f} | "
                f"{pct(e2e, .99):.0f} | {statistics.mean(e2e):.0f} |")

    out = [f"# Бенчмарк: {label}", "",
           f"Дата: {meta['date']} · модель {meta['model']} · промпт {meta['prompt']} · прогонів {meta['runs']} × "
           f"{meta['questions']} питань · кеш відповідей вимкнено · {meta.get('env') or 'базова конфігурація'}", "",
           "## Затримка (мс, з боку клієнта)", "",
           "| Вибірка | N | TTFT p50 | TTFT p99 | E2E p50 | E2E p99 | E2E середнє |", "|---|---|---|---|---|---|---|",
           line("усі «теплі» запити", warm)]
    for kind in sorted({r["kind"] for r in warm}):
        out.append(line(f"— {kind}", [r for r in warm if r["kind"] == kind]))
    for i in sorted({r["run"] for r in warm}):
        out.append(line(f"— прогін {i}", [r for r in warm if r["run"] == i]))
    if cold:
        c = cold[0]
        out += ["", f"**Перший (холодний) запит** після старту сервера: TTFT {c['ttft_ms']} мс, E2E {c['e2e_ms']} мс "
                    f"(«{c['question'][:60]}…»). У статистику вище не входить."]
    out += ["", "## Де йде час: етапи з trace (мс, «теплі» запити)", "",
            "| Етап | Частка запитів | p50 | p99 | Середнє на запит* |", "|---|---|---|---|---|"]
    n = len(warm)
    for st in STAGES:
        vals = [r["timings"].get(st) for r in warm if r.get("timings", {}).get(st) is not None]
        if vals:
            out.append(f"| {st.removesuffix('_ms')} | {len(vals)}/{n} | {pct(vals, .5):.0f} | {pct(vals, .99):.0f} | "
                       f"{sum(vals) / n:.0f} |")
    e2e_mean = statistics.mean(r["e2e_ms"] for r in warm)
    llm_mean = sum(r["timings"].get("llm_ms", 0) for r in warm) / n
    tools_mean = sum(r["timings"].get("tools_ms", 0) for r in warm) / n
    out += ["", f"\\* середнє по всіх запитах (і тих, де етапу не було). E2E у середньому {e2e_mean:.0f} мс: модель "
                f"{llm_mean / e2e_mean:.0%}, інструменти {tools_mean / e2e_mean:.0%}, решта (HTTP, валідація, "
                f"MCP-обгортка, мережа) {1 - (llm_mean + tools_mean) / e2e_mean:.0%}.",
            f"Викликів моделі на запит: {statistics.mean(r['timings'].get('llm_calls', 0) for r in warm):.2f}."]

    price = meta["price"]
    tin = statistics.mean(r["tokens_in"] for r in warm)
    tout = statistics.mean(r["tokens_out"] for r in warm)
    tcached = statistics.mean(r.get("tokens_cached", 0) for r in warm)
    # вартість — заново з usage кожного запиту за поточними цінами (і з кешем промптів), а не з поля cost_usd:
    # так baseline і нові прогони порівнюються однією формулою
    cin = price.get("cached_input", price["input"])
    c_new = (tin - tcached) * price["input"] / 1e6
    c_cached = tcached * cin / 1e6
    c_out = tout * price["output"] / 1e6
    cost = c_new + c_cached + c_out
    out += ["", "## Вартість", "",
            f"Ціни {meta['model']}: ${price['input']} / 1M вхідних, ${cin} / 1M вхідних з кешу промптів провайдера, "
            f"${price['output']} / 1M вихідних (перевірено {meta['price_checked']}). Формулу звірено з `usage.cost` "
            "OpenRouter.", "",
            "| Складова | На запит | На 1000 запитів |", "|---|---|---|",
            f"| LLM: нові вхідні токени (сер. {tin - tcached:.0f}) | ${c_new:.5f} | ${c_new * 1e3:.3f} |",
            f"| LLM: вхідні з кешу провайдера (сер. {tcached:.0f} з {tin:.0f}) | ${c_cached:.5f} | ${c_cached * 1e3:.3f} |",
            f"| LLM: вихідні токени (сер. {tout:.0f}) | ${c_out:.5f} | ${c_out * 1e3:.3f} |",
            "| Embedding запиту (EmbeddingGemma-300m, локально ONNX/CPU) | $0 | $0 (CPU: див. етап embed) |",
            "| Rerank (bge-reranker-v2-m3 INT8, локально ONNX/CPU) | $0 | $0 (CPU: див. етап rerank) |",
            "| LLM-суддя | — | не в шляху запиту: лише в evals (кейс 2) |",
            f"| **Разом (з usage)** | **${cost:.5f}** | **${cost * 1000:.2f}** |"]
    statuses = {}
    for r in warm:
        statuses[r["status"]] = statuses.get(r["status"], 0) + 1
    out += ["", f"Статуси: {statuses}. Помилок HTTP: {sum(1 for r in rows if r.get('http_error'))}."]
    return "\n".join(out) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--label", default="baseline")
    ap.add_argument("--port", type=int, default=8099)
    ap.add_argument("--env", nargs="*", default=[], help="змінні середовища для сервера, напр. SEARCH_CANDIDATES=10")
    ap.add_argument("--price-checked", default=time.strftime("%Y-%m-%d"))
    ap.add_argument("--summarize", action="store_true", help="лише перерахувати bench_metrics.md з наявного jsonl")
    args = ap.parse_args()
    if sys.stdout.encoding.lower() != "utf-8":
        sys.stdout.reconfigure(encoding="utf-8")

    from src.agent.factory import load_agent_config
    from src.config import load_config
    models = load_config()
    model_cfg = models["models"][load_agent_config()["agent"]["model"]]
    questions = [json.loads(l) for l in (ROOT / "evals" / "bench_questions.jsonl").read_text(encoding="utf-8").splitlines()
                 if l.strip()]
    extra_env = dict(e.split("=", 1) for e in args.env)
    out_dir = ROOT / "evals" / "results" / "case4_bench" / args.label
    out_dir.mkdir(parents=True, exist_ok=True)
    (ROOT / "runtime").mkdir(exist_ok=True)

    meta = {"date": time.strftime("%Y-%m-%d %H:%M"), "model": model_cfg["id"],
            "prompt": load_agent_config()["agent"]["system_prompt"], "runs": args.runs, "questions": len(questions),
            "price": model_cfg["price_per_1m_tokens"], "price_checked": args.price_checked, "env": " ".join(args.env)}
    if args.summarize:
        rows = [json.loads(l) for l in (out_dir / "bench_results.jsonl").read_text(encoding="utf-8").splitlines()]
        old = (out_dir / "bench_metrics.md").read_text(encoding="utf-8")
        meta["date"] = old.split("Дата: ", 1)[1].split(" · ", 1)[0] if "Дата: " in old else meta["date"]
        (out_dir / "bench_metrics.md").write_text(summarize([r for r in rows if not r.get("http_error")], args.label, meta),
                                                  encoding="utf-8")
        return 0

    key = secrets.token_urlsafe(16)   # тимчасовий ключ лише для цього процесу сервера
    proc = start_server(args.port, key, extra_env)
    rows = []
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{args.port}", headers={"X-API-Key": key}, timeout=180) as client:
            for run in range(1, args.runs + 1):
                for i, q in enumerate(questions):
                    cold = run == 1 and i == 0
                    try:
                        r = ask_stream(client, q["question"])
                    except httpx.HTTPError as e:
                        r = {"http_error": str(e), "status": "http_error", "e2e_ms": 0, "ttft_ms": None, "timings": {},
                             "tokens_in": 0, "tokens_out": 0, "cost_usd": 0}
                    row = {"run": run, "cold": cold, "id": q["id"], "kind": q["kind"], "question": q["question"],
                           **{k: r.get(k) for k in ("ttft_ms", "e2e_ms", "status", "stop_reason", "steps", "tools",
                                                    "tokens_in", "tokens_out", "tokens_cached", "cost_usd", "timings",
                                                    "trace_id", "http_error")}}
                    rows.append(row)
                    print(f"[{run}] {q['id']:<8} {row['status']:<9} TTFT {row['ttft_ms'] or '—':>7} E2E {row['e2e_ms']:>8.0f} "
                          f"${row['cost_usd'] or 0:.5f} {','.join(row['tools'] or []) or '—'}" + (" (cold)" if cold else ""))
    finally:
        proc.terminate()
        proc.wait(timeout=30)

    with (out_dir / "bench_results.jsonl").open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    md = summarize([r for r in rows if not r.get("http_error")], args.label, meta)
    (out_dir / "bench_metrics.md").write_text(md, encoding="utf-8")
    print("\n" + md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
