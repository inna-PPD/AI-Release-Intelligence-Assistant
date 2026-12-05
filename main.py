"""AI Release Intelligence Assistant — точка входу.

    python main.py run                                    # усі моделі × усі конфіги семплінгу + метрики
    python main.py run --models provider --sampling A --limit 3
    python main.py eval                                   # перерахувати метрики з results/*.jsonl
"""

import argparse
import csv
import json
import sys
from pathlib import Path

from src.config import ROOT, load_config
from src.evaluation.metrics import FIELDS, evaluate_run
from src.extraction.pipeline import load_documents, run_extraction
from src.extraction.prompts import load_prompt
from src.llm import LLMError, SamplingParams, make_client
from src.schema import DefectReport

GOLDEN_PATH = ROOT / "data" / "golden" / "golden_set.json"


def load_golden() -> dict[str, dict]:
    rows = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
    unreviewed = sum(not r.get("reviewed") for r in rows)
    if unreviewed:
        print(f"⚠ golden set: {unreviewed} з {len(rows)} записів ще не перевірені вручну (reviewed: false)")
    return {r["id"]: r["expected"] for r in rows}


def load_results(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def fmt(value, spec: str = ".2f", empty: str = "—") -> str:
    return empty if value is None else format(value, spec)


def print_summary(m: dict) -> None:
    print(f"  валідних {m['valid_pct']:.0f}% (ok {m['ok']}, repaired {m['repaired']}, failed {m['failed']})"
          f" · p50 {m['p50_ms']} ms · p95 {m['p95_ms']} ms · ${fmt(m['cost_per_1000_usd'], '.4f')} / 1000 док."
          f" · field accuracy {fmt(m['field_accuracy'])} ({m['golden_docs']} golden)")


def write_report_tables(metrics: list[dict], results_dir: Path) -> None:
    summary_cols = ["model", "prompt", "sampling", "docs", "valid_pct", "failed", "p50_ms", "p95_ms",
                    "cost_per_1000_usd", "field_accuracy"]
    with (results_dir / "metrics.csv").open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["run_id", *summary_cols, *FIELDS])
        for m in metrics:
            writer.writerow([m["run_id"], *(m[c] for c in summary_cols), *(m["fields"].get(fl) for fl in FIELDS)])

    lines = [
        "## Зведена таблиця",
        "",
        "| Модель | Промпт | Семплінг | Валідних | Failed | p50, мс | p95, мс | $ / 1000 док. | Field accuracy |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for m in metrics:
        lines.append(f"| {m['model']} | {m['prompt']} | {m['sampling']} | {m['valid_pct']:.0f}% | {m['failed']} "
                     f"| {m['p50_ms']} | {m['p95_ms']} | {fmt(m['cost_per_1000_usd'], '.4f')} | {fmt(m['field_accuracy'])} |")
    lines += ["", "## Точність по полях (golden set)", "",
              "| Поле | " + " | ".join(f"{m['model']} · {m['prompt'].split('/')[-1]} · {m['sampling']}" for m in metrics) + " |",
              "|---|" + "---|" * len(metrics)]
    for field in FIELDS:
        lines.append(f"| {field} | " + " | ".join(fmt(m["fields"].get(field)) for m in metrics) + " |")
    (results_dir / "metrics.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def cmd_run(args, config: dict) -> int:
    ex = config["extraction"]
    prompt = load_prompt(args.prompt or ex["prompt"])
    docs = load_documents([ROOT / p for p in config["data"]["inputs"]])
    if args.limit:
        docs = docs[: args.limit]
    golden = load_golden()
    model_keys = args.models.split(",") if args.models else config["run"]["models"]
    sampling_keys = args.sampling.split(",") if args.sampling else list(config["sampling"])
    print(f"Документів: {len(docs)} | промпт: {prompt.id} | моделі: {model_keys} | семплінг: {sampling_keys}")

    exit_code = 0
    for model_key in model_keys:
        model_cfg = config["models"][model_key]
        try:
            client = make_client(model_cfg, config)
        except LLMError as e:
            print(f"\n[{model_key}] пропущено: {e}")
            exit_code = 1
            continue
        for sampling_key in sampling_keys:
            params = SamplingParams(**config["sampling"][sampling_key], max_tokens=ex["max_tokens"])
            print(f"\n[{model_key}] {client.name} · семплінг {sampling_key} {config['sampling'][sampling_key]}")
            out_path, records = run_extraction(
                client, prompt, docs, DefectReport, sampling_key, params,
                ex["repair_attempts"], model_cfg["price_per_1m_tokens"], ROOT / config["data"]["results_dir"],
            )
            print_summary(evaluate_run(records, golden))
            print(f"  → {out_path.relative_to(ROOT)}")
    return exit_code


def cmd_eval(args, config: dict) -> int:
    results_dir = ROOT / config["data"]["results_dir"]
    paths = [Path(p) for p in args.files] if args.files else sorted(results_dir.glob("*.jsonl"))
    if not paths:
        print("Немає результатів у results/ — спершу запустіть: python main.py run")
        return 1
    golden = load_golden()
    metrics = []
    for path in paths:
        m = evaluate_run(load_results(path), golden)
        print(f"\n{path.name}")
        print_summary(m)
        metrics.append(m)
    write_report_tables(metrics, results_dir)
    print(f"\nТаблиці для звіту: {(results_dir / 'metrics.md').relative_to(ROOT)}, {(results_dir / 'metrics.csv').relative_to(ROOT)}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="AI Release Intelligence Assistant")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="прогнати extraction і зберегти результати в results/")
    run.add_argument("--models", help="ключі з config/models.yaml через кому, напр. provider,local")
    run.add_argument("--sampling", help="конфіги семплінгу через кому, напр. A,B")
    run.add_argument("--prompt", help="версія промпту, напр. extract_defect/v1 (за замовчуванням — з конфігу)")
    run.add_argument("--limit", type=int, help="обробити лише перші N документів")
    ev = sub.add_parser("eval", help="порахувати метрики для results/*.jsonl і зберегти metrics.md / metrics.csv")
    ev.add_argument("files", nargs="*", help="конкретні файли результатів (за замовчуванням — усі)")
    sub.add_parser("ingest", help="кейс 2: корпус → очищення → чанки (data/processed/)")
    se = sub.add_parser("search", help="кейс 2: пошук по корпусу")
    se.add_argument("question")
    se.add_argument("--mode", default="hybrid_rerank", choices=["vector", "bm25", "hybrid", "hybrid_rerank"])
    se.add_argument("-k", type=int, default=5)
    se.add_argument("--filter", action="append", default=[], metavar="KEY=VALUE",
                    help="фільтр за метаданими, напр. product='CoE Starter Kit', source=synthetic, date_from=2025-01-01")
    sub.add_parser("retrieval-eval", help="кейс 2: recall@k / MRR для конфігурацій пошуку → evals/results/")
    ask = sub.add_parser("ask", help="кейс 2: відповідь на питання з джерелами (RAG)")
    ask.add_argument("question")
    ask.add_argument("--filter", action="append", default=[], metavar="KEY=VALUE")
    ask.add_argument("--prompt", help="версія промпту, напр. rag_answer/v1")
    ask.add_argument("--json", action="store_true", help="повний результат: джерела, токени, вартість")
    re_ = sub.add_parser("rag-eval", help="кейс 2: тестсет → відповіді → оцінки → evals/results/rag_metrics.md")
    re_.add_argument("--ci", action="store_true", help="код виходу 1, якщо метрика нижче порогу (для GitHub Actions)")
    sub.add_parser("calibrate", help="кейс 2: згода LLM-судді з ручною розміткою → evals/results/judge_calibration.md")
    sub.add_parser("case2", help="кейс 2 однією командою: ingest → якість пошуку → evals відповідей")
    ag = sub.add_parser("agent", help="кейс 3: агент з інструментами (пошук, трекер, тікети)")
    ag.add_argument("question")
    ag.add_argument("--faults", help="імітація збоїв, напр. 503:get_release (за замовчуванням — змінна FAULTS)")
    ag.add_argument("--trace", action="store_true", help="показати trace: кроки, виклики інструментів, помилки")
    ch = sub.add_parser("chat", help="кейс 3: діалог з агентом — пам'ять розмови, /good, /bad <виправлення>, /memory")
    ch.add_argument("--faults", help="імітація збоїв, напр. 503:get_release")
    ae = sub.add_parser("agent-eval", help="кейс 3: набір задач агента → evals/results/agent/")
    ae.add_argument("--only", help="id задач через кому, напр. a01,a14")
    ae.add_argument("--runs", type=int, default=1, help="скільки разів прогнати набір (результат моделі плаває)")
    ae.add_argument("--out", help="папка результатів замість evals/results/agent (напр. evals/results/case4_*)")
    sub.add_parser("guard-eval", help="кейс 4: атаки й нормальні запити через API → evals/results/case4_guardrails/")
    args = parser.parse_args()

    if sys.stdout.encoding.lower() != "utf-8":
        sys.stdout.reconfigure(encoding="utf-8")  # кирилиця в консолі Windows
    if args.command == "ingest":
        return cmd_ingest()
    if args.command == "search":
        return cmd_search(args)
    if args.command == "retrieval-eval":
        return cmd_retrieval_eval()
    if args.command == "ask":
        return cmd_ask(args)
    if args.command == "rag-eval":
        return cmd_rag_eval(args)
    if args.command == "case2":
        args.ci = True
        return cmd_ingest() or cmd_retrieval_eval() or cmd_rag_eval(args)
    if args.command == "calibrate":
        from src.rag.evals import calibrate
        print(calibrate())
        return 0
    if args.command == "agent":
        return cmd_agent(args)
    if args.command == "chat":
        return cmd_chat(args)
    if args.command == "guard-eval":
        from src.guardrails.evals import run_guard_eval
        return run_guard_eval()
    if args.command == "agent-eval":
        from src.agent.evals import run_agent_eval
        return run_agent_eval(only=args.only.split(",") if args.only else None, runs=args.runs, out=args.out)
    config = load_config()
    return cmd_run(args, config) if args.command == "run" else cmd_eval(args, config)


def cmd_ingest() -> int:
    from src.ingest.pipeline import run_ingest  # імпорт тут: PDF/DOCX-бібліотеки потрібні лише кейсу 2

    t = run_ingest()["totals"]
    print(f"Документів: {t['documents']} {t['documents_by_format']} · дублікатів документів: {t['duplicate_documents']}")
    print(f"Чанків: {t['chunks']} · видалено дублікатів чанків: {t['duplicate_chunks_removed']}")
    print("→ data/processed/chunks.jsonl, chunks_fixed.jsonl, manifest.json, chunking_comparison.md")
    return 0


def cmd_search(args) -> int:
    from src.ingest.pipeline import load_rag_config
    from src.rag.search import Retriever

    filters = dict(f.split("=", 1) for f in args.filter)
    retriever = Retriever(load_rag_config())
    for rank, hit in enumerate(retriever.search(args.question, mode=args.mode, k=args.k, filters=filters or None), 1):
        c = hit.chunk
        scores = " ".join(f"{k}={v:.3f}" for k, v in hit.scores.items() if v is not None)
        print(f"\n{rank}. [{c['chunk_id']}] {c['title']} › {c['section']}  ({c.get('version') or c.get('date')})\n   {scores}")
        print("   " + c["text"][:300].replace("\n", "\n   "))
    retriever.close()
    return 0


def cmd_ask(args) -> int:
    from src.ingest.pipeline import load_rag_config
    from src.rag.answer import RagPipeline

    pipeline = RagPipeline(load_rag_config(), prompt_id=args.prompt)
    answer = pipeline.ask(args.question, filters=dict(f.split("=", 1) for f in args.filter) or None)
    if args.json:
        print(json.dumps(answer.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(answer.render())
        m = answer.meta
        print(f"\n[{answer.status} · {m.get('model')} · {m.get('prompt_version')} · контекст {m.get('context_tokens', 0)} ток."
              f" · ${m.get('cost_usd', 0):.5f} · {m.get('latency_ms')} мс]")
    pipeline.retriever.close()
    return 0 if answer.status != "failed" else 1


def confirm_in_console(tool: str, tool_args: dict) -> bool:
    """Підтвердження дії з побічним ефектом людиною — у коді, а не в промпті."""
    print(f"\n⚠ Агент хоче виконати дію «{tool}»:")
    for k, v in tool_args.items():
        print(f"   {k}: {v}")
    try:
        return input("Підтвердити? [y/N] ").strip().lower() in ("y", "yes", "т", "так")
    except EOFError:
        return False  # неінтерактивний запуск — дія не виконується


def cmd_agent(args) -> int:
    import os

    from src.agent.factory import build_agent, close_shared

    agent = build_agent(confirm=confirm_in_console, faults=args.faults or os.getenv("FAULTS"))
    result = agent.run(args.question)
    close_shared()
    if args.trace:
        for e in result.trace:
            print(json.dumps(e, ensure_ascii=False))
        print()
    print(result.render())
    return 0 if result.status != "failed" else 1


CHAT_HELP = """Команди: /good — відповідь добра · /bad <як мало бути> — виправлення, агент запам'ятає
/rule <правило> — правило для всіх відповідей · /memory — що зараз у пам'яті · /forget — стерти уроки · /exit"""


def cmd_chat(args) -> int:
    import os

    from src.agent.factory import build_agent, build_session, close_shared

    session = build_session(build_agent(confirm=confirm_in_console, faults=args.faults or os.getenv("FAULTS")))
    print("Агент Release Intelligence. " + CHAT_HELP)
    while True:
        try:
            line = input("\nВи: ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not line:
            continue
        cmd, _, rest = line.partition(" ")
        try:
            if cmd == "/exit":
                break
            if cmd == "/good":
                session.rate("up")
                print("👍 збережено")
            elif cmd in ("/bad", "/rule"):
                item = session.rate("down", rest or None, scope="global" if cmd == "/rule" else "question")
                print(f"👎 збережено як урок {item['id']}" + ("" if rest else " (без виправлення — лише в кандидати тестів)"))
            elif cmd == "/memory":
                c = session.conversation
                print(f"Розмова: {len(c.turns)} повідомлень, ~{c.tokens()} токенів, стискань {c.compactions}")
                if c.summary:
                    print("Підсумок:\n" + c.summary)
                lessons = [i for i in session.feedback.items() if i["correction"]]
                print(f"Уроки з відгуків ({len(lessons)}):" if lessons else "Уроків з відгуків немає.")
                for i in lessons:
                    print(f"  {i['id']} [{i['created_at'][:10]}, {i['scope']}] {i['correction']}")
            elif cmd == "/forget":
                print(f"Видалено уроків: {session.feedback.forget()}")
            elif cmd.startswith("/"):
                print(CHAT_HELP)
            else:
                print("\nАгент: " + session.ask(line).render())
        except ValueError as e:
            print(f"⚠ {e}")
    close_shared()
    return 0


def cmd_rag_eval(args) -> int:
    from src.ingest.pipeline import load_rag_config
    from src.rag.evals import run_rag_eval

    summary, failures = run_rag_eval(load_rag_config())
    keys = ["refusal_accuracy", "source_hit", "key_facts", "citations_ok", "judge_correctness", "faithfulness"]
    print("\n" + " · ".join(f"{k} {summary[k]:.2f}" for k in keys if summary[k] is not None)
          + f" · failed {summary['failed']} · ${summary['cost_per_1000_questions_usd']:.2f} / 1000 питань")
    print("→ evals/results/rag_metrics.md, rag_answers.jsonl")
    if failures:
        print("❌ нижче порогу: " + "; ".join(failures))
        return 1 if args.ci else 0
    print("✅ усі пороги пройдено")
    return 0


def cmd_retrieval_eval() -> int:
    from src.ingest.pipeline import load_rag_config
    from src.rag.retrieval_eval import run_retrieval_eval

    path = run_retrieval_eval(load_rag_config())
    print(f"\n→ {path.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
