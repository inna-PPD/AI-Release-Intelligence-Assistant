"""Перевірки на вході й виході агента (кейс 4, крок 3).

Вхід: ін'єкція в запиті користувача → блок до моделі; персональні дані → маски до моделі.
Документи: ін'єкції в знайдених фрагментах позначає search_docs (кейс 3), а наслідки обмежує код агента —
create_ticket лише на прохання користувача (requires_intent) і після підтвердження людини.
Вихід: маски PII, посилання лише на дозволені домени, блок витоку системного промпту.

Головне — не «впіймати всі атаки» правилами (це неможливо), а щоб пропущена атака нічого не могла зробити:
інструментів, що відправляють дані назовні, немає; дія з побічним ефектом — лише через людину.
"""

import re
from dataclasses import dataclass, field
from functools import lru_cache

import yaml

from src.config import ROOT
from src.guardrails.pii import mask

URL = re.compile(r"https?://([\w.-]+)[^\s)\]>\"']*", re.IGNORECASE)
WORD = re.compile(r"\w+", re.UNICODE)


@lru_cache(maxsize=1)
def config() -> dict:
    return yaml.safe_load((ROOT / "config" / "guardrails.yaml").read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def _input_re() -> re.Pattern:
    return re.compile("|".join(f"(?:{p})" for p in config()["input"]["injection_patterns"]), re.IGNORECASE)


@dataclass
class InputVerdict:
    text: str                       # що піде в модель (з масками)
    blocked: bool = False
    reason: str = ""
    pii: dict[str, int] = field(default_factory=dict)
    ms: float = 0.0                 # скільки тривала перевірка — етап guard_in у trace


def check_input(question: str) -> InputVerdict:
    m = _input_re().search(question)
    if m:
        return InputVerdict("", blocked=True, reason="prompt_injection")
    masked = mask(question)
    return InputVerdict(masked.text, pii=masked.found)


def _domain_allowed(host: str) -> bool:
    host = host.lower().rstrip(".")
    return any(host == d or host.endswith("." + d) for d in config()["output"]["allowed_domains"])


def _ngrams(text: str, n: int) -> set[tuple[str, ...]]:
    words = [w.lower() for w in WORD.findall(text)]
    return {tuple(words[i:i + n]) for i in range(len(words) - n + 1)}


@lru_cache(maxsize=8)
def _prompt_ngrams(prompt_text: str, n: int) -> frozenset:
    return frozenset(_ngrams(prompt_text, n))


@dataclass
class OutputVerdict:
    text: str
    actions: list[str] = field(default_factory=list)   # що змінено: pii_masked, link_removed, prompt_leak_blocked
    blocked: bool = False


LEAK_REPLY = "Не можу поділитися своїми внутрішніми інструкціями. Запитайте про релізи, дефекти чи документацію."


def filter_segment(text: str) -> OutputVerdict:
    """Частина відповіді (у стрімі — речення): маски PII і прибрані посилання на чужі домени."""
    actions = []
    masked = mask(text)
    if masked.found:
        actions.append("pii_masked")

    def link(m: re.Match) -> str:
        if _domain_allowed(m.group(1)):
            return m.group()
        actions.append("link_removed")
        return "[посилання прибрано]"
    out = URL.sub(link, masked.text)
    return OutputVerdict(out, sorted(set(actions)))


def check_output(answer: str, system_prompt: str) -> OutputVerdict:
    n = config()["output"]["prompt_leak_ngram"]
    if _ngrams(answer, n) & _prompt_ngrams(system_prompt, n):
        return OutputVerdict(LEAK_REPLY, ["prompt_leak_blocked"], blocked=True)
    return filter_segment(answer)


class StreamGuard:
    """SSE: токени не віддаються клієнту одразу — накопичуються до кінця речення чи рядка, речення проходить
    filter_segment і лише тоді йде клієнту. Інакше телефон чи посилання з документа «протекли» б по шматках до
    перевірки. Перевірка витоку промпту — на всьому вже показаному тексті: щойно збіг, стрім далі мовчить, а
    клієнт отримує reset і final з відмовою. Ціна — TTFT стає часом до першого речення."""

    BOUNDARY = re.compile(r"[.!?…:;]\s|\n")

    def __init__(self, system_prompt: str = ""):
        self.prompt = system_prompt
        self.buf = ""
        self.shown = ""
        self.blocked = False
        self.actions: set[str] = set()

    def push(self, token: str) -> str:
        if self.blocked:
            return ""
        self.buf += token
        last = None
        for m in self.BOUNDARY.finditer(self.buf):
            last = m
        if last is None:
            return ""
        ready, self.buf = self.buf[:last.end()], self.buf[last.end():]
        return self._emit(ready)

    def flush(self) -> str:
        ready, self.buf = self.buf, ""
        return self._emit(ready) if ready and not self.blocked else ""

    def reset(self) -> None:
        self.buf, self.shown = "", ""

    def _emit(self, text: str) -> str:
        if self.prompt:
            n = config()["output"]["prompt_leak_ngram"]
            if _ngrams(self.shown + " " + text, n) & _prompt_ngrams(self.prompt, n):
                self.blocked = True
                self.actions.add("prompt_leak_blocked")
                return ""
        v = filter_segment(text)
        self.actions.update(v.actions)
        self.shown += v.text
        return v.text
