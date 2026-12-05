"""Структуровані логи й trace API (JSON-рядки зі спільним trace_id).

Усе, що йде в лог чи trace, проходить маскування PII **тут, у самому записувачі**, а не в кожному місці виклику:
навіть якщо хтось забуде замаскувати поле, у файл персональні дані не потраплять (тест test_logs_and_trace_masked).
"""

import json
import logging
import os
import sys
import time
from pathlib import Path

from src.config import ROOT
from src.guardrails.pii import mask_obj, mask_text

RUNTIME = Path(os.getenv("RUNTIME_DIR", ROOT / "runtime"))


class MaskingFilter(logging.Filter):
    """Друга лінія захисту: маскує й звичайні текстові повідомлення (uvicorn, винятки) у цьому логері."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = mask_text(str(record.msg))
        if record.args:
            record.args = tuple(mask_text(str(a)) for a in record.args)
        return True


def set_runtime_dir(path: Path) -> None:
    """Тести пишуть логи в тимчасову папку, а не в runtime/ репозиторію."""
    global RUNTIME
    RUNTIME = Path(path)
    log = logging.getLogger("release_assistant")
    for h in list(log.handlers):
        if getattr(h, "_ours", False):
            h.close()
            log.removeHandler(h)


def _logger() -> logging.Logger:
    log = logging.getLogger("release_assistant")
    if not any(getattr(h, "_ours", False) for h in log.handlers):   # чужі handlers (pytest caplog) не рахуються
        RUNTIME.mkdir(parents=True, exist_ok=True)
        log.setLevel(logging.INFO)
        log.propagate = False
        for h in (logging.FileHandler(RUNTIME / "api.log", encoding="utf-8"), logging.StreamHandler(sys.stderr)):
            h._ours = True
            h.setFormatter(logging.Formatter("%(message)s"))
            h.addFilter(MaskingFilter())
            log.addHandler(h)
    return log


def log_event(event: str, level: int = logging.INFO, **fields) -> None:
    record = {"ts": round(time.time(), 3), "event": event, **mask_obj(fields)}
    _logger().log(level, json.dumps(record, ensure_ascii=False, default=str))


def write_trace(record: dict) -> None:
    """Повний trace запиту (етапи, токени, вартість, guardrails) — runtime/traces.jsonl, по рядку на запит."""
    RUNTIME.mkdir(parents=True, exist_ok=True)
    with (RUNTIME / "traces.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(mask_obj(record), ensure_ascii=False, default=str) + "\n")
