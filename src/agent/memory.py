"""Пам'ять агента (кейс 3, крок 3).

Короткострокова — Conversation: історія діалогу в межах бюджету токенів.
- Зберігаються пари «питання користувача → відповідь агента» (без проміжних викликів інструментів: результати
  пошуку великі й застарівають, а відповідь уже містить потрібні факти з джерелами).
- Коли історія перевищує budget_tokens, найстаріші пари (але не останні keep_last повідомлень) стискаються
  LLM-підсумком (prompts/agent_summary) і викидаються. Підсумок сам обмежений ~120 словами.
- Для перевірок у коді (версію назвав користувач? просив тікет?) окремо тримаються всі репліки користувача —
  вони не стискаються, бо підсумок пише модель, а перевірки мають спиратися на слова людини.
- Живе лише в межах сесії (python main.py chat): після виходу не зберігається.

Довгострокова — FeedbackStore: уроки з відгуків користувача між сесіями (runtime/feedback.json).
- 👎 з виправленням → урок «на питання X користувач виправив: Y»; 👍 лише рахується.
- У кожен запит потрапляють до max_lessons найрелевантніших уроків (перетин слів з питанням) + загальні правила.
- Застаріле видаляється: старші за ttl_days; дубль того самого виправлення замінює старий; понад max_items —
  видаляються найстаріші; /forget — вручну.
- Кожен 👎 також пишеться в evals/feedback_candidates.jsonl — кандидати в набір задач після ручного перегляду.
"""

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from src.config import ROOT
from src.extraction.prompts import load_prompt
from src.ingest.chunking import count_tokens
from src.llm import SamplingParams

FEEDBACK_PATH = ROOT / "runtime" / "feedback.json"
CANDIDATES_PATH = ROOT / "evals" / "feedback_candidates.jsonl"
WORD_RE = re.compile(r"[\w.\-]{3,}", re.UNICODE)

Summarizer = Callable[[str, list[dict]], str]


def llm_summarizer(llm, prompt_id: str = "agent_summary/v1") -> Summarizer:
    prompt = load_prompt(prompt_id)

    def summarize(summary: str, msgs: list[dict]) -> str:
        text = "\n".join(f"{m['role']}: {m['content']}" for m in msgs)
        r = llm.chat(prompt.messages_for(summary=summary or "—", messages=text), None,
                     SamplingParams(temperature=0.0, max_tokens=300))
        return r.content.strip()

    return summarize


@dataclass
class Conversation:
    summarizer: Summarizer
    budget_tokens: int = 2000     # історія (підсумок + повідомлення) у кожному запиті
    keep_last: int = 4            # останні повідомлення (2 пари) не стискаються ніколи
    turns: list[dict] = field(default_factory=list)
    summary: str = ""
    user_log: list[str] = field(default_factory=list)
    compactions: int = 0

    def history(self) -> list[dict]:
        head = [{"role": "system", "content": f"Підсумок попередньої частини розмови:\n{self.summary}"}] if self.summary else []
        return head + self.turns

    def user_text(self) -> str:
        return "\n".join(self.user_log)

    def tokens(self) -> int:
        return count_tokens(json.dumps(self.history(), ensure_ascii=False))

    def add(self, question: str, answer: str) -> None:
        self.user_log.append(question)
        self.turns += [{"role": "user", "content": question}, {"role": "assistant", "content": answer}]
        self._compact()

    def _compact(self) -> None:
        while self.tokens() > self.budget_tokens and len(self.turns) > self.keep_last:
            n = max(2, len(self.turns) - self.keep_last)
            n -= n % 2                                   # стискаємо цілими парами
            old, self.turns = self.turns[:n], self.turns[n:]
            self.summary = self.summarizer(self.summary, old)
            self.compactions += 1


class FeedbackStore:
    def __init__(self, path: Path = FEEDBACK_PATH, candidates_path: Path | None = CANDIDATES_PATH,
                 max_items: int = 30, ttl_days: int = 90, max_lessons: int = 5):
        self.path, self.candidates_path = path, candidates_path
        self.max_items, self.ttl, self.max_lessons = max_items, timedelta(days=ttl_days), max_lessons

    def _load(self) -> list[dict]:
        return json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else []

    def _save(self, items: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")

    def add(self, rating: str, question: str, answer: str, correction: str | None = None,
            scope: str = "question", now: datetime | None = None) -> dict:
        """rating: up | down. scope: question — урок для схожих питань; global — правило для всіх відповідей."""
        if rating not in ("up", "down"):
            raise ValueError("rating: up | down")
        now = now or datetime.now(timezone.utc)
        item = {"id": f"fb-{int(now.timestamp() * 1000)}", "rating": rating, "scope": scope, "question": question,
                "answer": answer[:500], "correction": (correction or "").strip() or None,
                "created_at": now.isoformat(timespec="seconds")}
        items = [i for i in self._prune(self._load(), now)
                 if not (item["correction"] and i.get("correction") == item["correction"])]   # дубль замінює старий
        items.append(item)
        self._save(items[-self.max_items:])
        if rating == "down" and self.candidates_path is not None:
            self.candidates_path.parent.mkdir(parents=True, exist_ok=True)
            with self.candidates_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"question": question, "bad_answer": answer[:500], "correction": item["correction"],
                                    "created_at": item["created_at"], "reviewed": False}, ensure_ascii=False) + "\n")
        return item

    def _prune(self, items: list[dict], now: datetime) -> list[dict]:
        return [i for i in items if now - datetime.fromisoformat(i["created_at"]) <= self.ttl]

    def items(self, now: datetime | None = None) -> list[dict]:
        items = self._load()
        kept = self._prune(items, now or datetime.now(timezone.utc))
        if len(kept) != len(items):
            self._save(kept)
        return kept

    def forget(self, item_id: str | None = None) -> int:
        items = self._load()
        kept = [] if item_id is None else [i for i in items if i["id"] != item_id]
        self._save(kept)
        return len(items) - len(kept)

    def lessons(self, question: str, now: datetime | None = None) -> list[dict]:
        """Уроки для цього питання: усі global + до max_lessons найближчих за словами question-уроків."""
        q = {w.lower() for w in WORD_RE.findall(question)}
        lessons = [i for i in self.items(now) if i["correction"]]
        glob = [i for i in lessons if i["scope"] == "global"]
        scored = sorted(((len(q & {w.lower() for w in WORD_RE.findall(i["question"] + " " + i["correction"])}), i)
                         for i in lessons if i["scope"] != "global"), key=lambda x: -x[0])
        return glob + [i for s, i in scored if s > 0][: self.max_lessons]

    def memory_block(self, question: str, now: datetime | None = None) -> str | None:
        lessons = self.lessons(question, now)
        if not lessons:
            return None
        lines = ["Уроки з відгуків користувача (його виправлення попередніх відповідей). Дотримуйся їх, якщо вони "
                 "стосуються питання; факти все одно бери з інструментів:"]
        for i in lessons:
            when = i["created_at"][:10]
            lines.append(f"- [{when}] правило для всіх відповідей: {i['correction']}" if i["scope"] == "global"
                         else f"- [{when}] на питання «{i['question'][:150]}» користувач виправив: {i['correction']}")
        return "\n".join(lines)
