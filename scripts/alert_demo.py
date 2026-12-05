"""Демонстрація алерту provider_errors на живому API (кейс 4, крок 4).

Піднімає API з LLM_FAULTS=503 (провайдер «лежить»), шле 6 запитів, чекає перевірку алертів (кожні 30 с) і
зберігає докази: відповіді, GET /metrics і рядок алерту з логу → evals/results/case4_observability/.

    python scripts/alert_demo.py
"""

import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    if sys.stdout.encoding.lower() != "utf-8":
        sys.stdout.reconfigure(encoding="utf-8")
    key, port = secrets.token_urlsafe(16), 8098
    runtime = Path(tempfile.mkdtemp(prefix="alert_demo_"))
    env = {**os.environ, "LLM_FAULTS": "503", "REDIS_URL": "memory://", "API_KEYS": f"demo:{key}",
           "RUNTIME_DIR": str(runtime)}
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "src.api.app:app", "--port", str(port)], cwd=ROOT,
                            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    out = ROOT / "evals" / "results" / "case4_observability"
    out.mkdir(parents=True, exist_ok=True)
    lines = []
    try:
        base = f"http://127.0.0.1:{port}"
        for _ in range(200):
            try:
                if httpx.get(base + "/health", timeout=2).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(1.5)
        h = {"X-API-Key": key}
        for i in range(6):
            r = httpx.post(base + "/ask", json={"question": f"Які відкриті дефекти в релізі 1.5.{i}?"}, headers=h, timeout=60)
            lines.append(f"POST /ask #{i + 1} → HTTP {r.status_code}, Retry-After={r.headers.get('retry-after')}, "
                         f"stop_reason={r.json().get('stop_reason')}, answer={r.json().get('answer')!r}")
            print(lines[-1])
        m = httpx.get(base + "/metrics?minutes=5", headers=h).json()
        print("waiting for alert check (≤ 35 s)…")
        alert = None
        for _ in range(40):
            log = (runtime / "api.log").read_text(encoding="utf-8") if (runtime / "api.log").exists() else ""
            alert = next((l for l in log.splitlines() if '"event": "alert"' in l), None)
            if alert:
                break
            time.sleep(1)
    finally:
        proc.terminate()
        proc.wait(timeout=30)
    report = ["# Демонстрація алерту provider_errors", "",
              f"{time.strftime('%Y-%m-%d %H:%M')} · API з `LLM_FAULTS=503` (провайдер моделі відповідає 503), "
              "Redis у пам'яті · `python scripts/alert_demo.py`", "", "## Запити", "", *[f"- {l}" for l in lines], "",
              "## GET /metrics?minutes=5 (помилки)", "", "```json", json.dumps(m["errors"], ensure_ascii=False, indent=2),
              "```", "", "## Рядок алерту з runtime/api.log", "", "```json",
              json.dumps(json.loads(alert), ensure_ascii=False, indent=2) if alert else "АЛЕРТ НЕ СПРАЦЮВАВ", "```"]
    (out / "alert_demo.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    print("\n".join(report[-8:]))
    return 0 if alert else 1


if __name__ == "__main__":
    sys.exit(main())
