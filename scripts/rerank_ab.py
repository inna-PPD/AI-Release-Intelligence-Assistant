"""A/B кількості кандидатів для reranker (кейс 4, крок 2): якість пошуку і час на тих самих питаннях кейсу 2.

    python scripts/rerank_ab.py 20 15 10 8  →  evals/results/case4_bench/rerank_ab.md

k=5 — як в агента (config/rag.yaml → search.top_k). Метрики ті самі, що в retrieval eval кейсу 2.
"""

import os
import statistics
import sys
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.rag.retrieval_eval import first_relevant_rank, load_questions, metrics  # noqa: E402
from src.rag.search import Retriever  # noqa: E402


def main() -> int:
    if sys.stdout.encoding.lower() != "utf-8":
        sys.stdout.reconfigure(encoding="utf-8")
    values = [int(v) for v in sys.argv[1:]] or [20, 10]
    cfg = yaml.safe_load((ROOT / "config" / "rag.yaml").read_text(encoding="utf-8"))
    questions = load_questions(ROOT / cfg["retrieval_eval"]["questions"])
    k = cfg["search"]["top_k"]
    retriever = Retriever(cfg)
    retriever.search("warm up", k=1)
    rows = []
    for n in values:
        os.environ["RERANK_CANDIDATES"] = str(n)
        ranks, times = {}, []
        for q in questions:
            t = {}
            ranks[q["id"]] = first_relevant_rank(retriever.search(q["question"], k=k, timings=t), q)
            times.append(t["rerank_ms"])
        m = metrics(ranks, [1, 3, 5])
        rows.append((n, m, statistics.median(times), max(times), ranks))
        print(f"кандидатів {n:>2}: recall@1 {m['recall@1']:.2f} @5 {m['recall@5']:.2f} MRR {m['mrr@10']:.3f} "
              f"rerank p50 {statistics.median(times):.0f} мс")
    retriever.close()
    base = rows[0][4]
    lines = ["# A/B: кандидатів для reranker", "",
             f"{len(questions)} питань retrieval eval кейсу 2 ({cfg['retrieval_eval']['questions']}), hybrid_rerank, k={k}.",
             "", "| Кандидатів | recall@1 | recall@3 | recall@5 | MRR@5 | rerank p50, мс | rerank max, мс | гірше, ніж з "
             f"{values[0]} |", "|---|---|---|---|---|---|---|---|"]
    for n, m, p50, mx, ranks in rows:
        worse = [qid for qid in ranks if (ranks[qid] or 99) > (base[qid] or 99)]
        lines.append(f"| {n} | {m['recall@1']:.2f} | {m['recall@3']:.2f} | {m['recall@5']:.2f} | {m['mrr@10']:.3f} | "
                     f"{p50:.0f} | {mx:.0f} | {', '.join(worse) or '—'} |")
    out = ROOT / "evals" / "results" / "case4_bench" / "rerank_ab.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(out.relative_to(ROOT))
    return 0


if __name__ == "__main__":
    sys.exit(main())
