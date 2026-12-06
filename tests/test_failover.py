"""Failover (кейс 4, крок 5): основна модель лежить → запасна; обидві лежать → 503, а не 500. Без мережі."""

import asyncio

import pytest

from src.llm import ChatResult, LLMError
from src.llm.fallback import FallbackLLM
from src.llm.faults import FaultyLLM
from tests.test_agent import FakeLLM, call, final, make_agent
from tests.test_api import KEY, env  # noqa: F401 — фікстура env

P_PRICE = {"input": 0.15, "output": 0.60}
F_PRICE = {"input": 0.10, "output": 0.40}


class Named(FakeLLM):
    def __init__(self, name, script):
        super().__init__(script)
        self.name = name


def fb(primary_script, secondary_script, primary_fault=None, breaker_s=60):
    primary = Named("openai/gpt-4o-mini", primary_script)
    p = FaultyLLM(primary, primary_fault) if primary_fault else primary
    secondary = Named("anthropic/claude-haiku-5.5", secondary_script)
    return FallbackLLM(p, secondary, breaker_s=breaker_s,
                       prices={"openai/gpt-4o-mini": P_PRICE, "anthropic/claude-haiku-5.5": F_PRICE}), primary, secondary


def test_primary_ok_no_fallback():
    llm, primary, secondary = fb([final("основна")], [final("запасна")])
    r = llm.chat([], None, None)
    assert r.content == "основна" and r.fallback is False and secondary.calls == []


@pytest.mark.parametrize("fault", ["503", "429", "timeout"])
def test_primary_down_secondary_answers(fault):
    llm, _, secondary = fb([final()], [final("запасна")], primary_fault=fault)
    r = llm.chat([], None, None)
    assert r.content == "запасна" and r.fallback is True and r.model == "anthropic/claude-haiku-5.5"
    assert fault in r.fallback_reason or "timed out" in r.fallback_reason


def test_circuit_breaker_skips_primary_then_retries():
    llm, primary, secondary = fb([final("основна")], [final("запасна")], primary_fault="503x1", breaker_s=60)
    assert llm.chat([], None, None).fallback is True          # збій → breaker відкрито
    r = llm.chat([], None, None)
    assert r.fallback is True and r.fallback_reason == "circuit_open" and primary.calls == []  # основну навіть не кличемо
    llm._open_until = 0                                         # минуло breaker_s
    assert llm.chat([], None, None).content == "основна"        # основна знову працює (503x1 вичерпано)


def test_both_down_raises_llm_error():
    llm, _, secondary = fb([final()], [final()], primary_fault="503")
    secondary.chat = lambda *a, **k: (_ for _ in ()).throw(LLMError("APIStatusError: 502"))
    with pytest.raises(LLMError, match="запасна"):
        llm.chat([], None, None)


def test_async_path_and_cost_by_responding_model(tmp_path):
    llm, _, _ = fb([final()], [ChatResult("запасна [S1]", [], 1_000_000, 0, 5)], primary_fault="503")
    agent, _ = make_agent(tmp_path, [final()])
    agent.llm = llm
    res = asyncio.run(agent.arun("Коли code freeze?"))
    assert res.status == "answered" and res.meta["fallback_model"] == "anthropic/claude-haiku-5.5"
    assert res.cost_usd == pytest.approx(0.10)                  # 1M вхідних за ціною запасної, не основної
    llm_ev = [e for e in res.trace if e["type"] == "llm"][0]
    assert llm_ev["fallback"] is True and llm_ev["model"] == "anthropic/claude-haiku-5.5"


def test_api_primary_down_still_200_with_fallback(env, tmp_path):
    """Провайдер основної моделі лежить (LLM_FAULTS=503): користувач отримує відповідь (200), відповідь не кешується,
    метрика fallback_used і частка збоїв основної — у /metrics."""
    llm, _, _ = fb([final()], [call("get_release", {"version": "1.5.2"}), final("Реліз 1.5.2 вийшов 2026-08-25.")],
                   primary_fault="503")
    agent, _ = make_agent(tmp_path, [final()])
    agent.llm = llm
    client, _, _ = env(None, agent=agent)
    r = client.post("/ask", json={"question": "Коли вийшов 1.5.2?"}, headers=KEY)
    assert r.status_code == 200 and r.json()["answer"].startswith("Реліз 1.5.2")
    r2 = client.post("/ask", json={"question": "Коли вийшов 1.5.2?"}, headers=KEY).json()
    assert r2["cached"] is False                                # відповідь запасної моделі не кешуємо
    m = client.get("/metrics?minutes=5", headers=KEY).json()["errors"]
    assert m["fallback_used"] == 2 and m["llm_error"] == 0 and m["primary_failure_rate"] == 1.0


def test_api_both_down_is_503_not_500(env, tmp_path):
    llm, _, secondary = fb([final()], [final()], primary_fault="503")
    secondary.chat = lambda *a, **k: (_ for _ in ()).throw(LLMError("APITimeoutError"))
    agent, _ = make_agent(tmp_path, [final()])
    agent.llm = llm
    client, _, _ = env(None, agent=agent)
    r = client.post("/ask", json={"question": "Що нового в 1.6.0?"}, headers=KEY)
    assert r.status_code == 503 and r.headers["Retry-After"] and r.json()["stop_reason"] == "llm_error"


def test_build_llm_wraps_fallback_and_can_be_switched_off(monkeypatch):
    """З конфігу: основна з 1 повтором + запасна іншого провайдера; FALLBACK=off — лише основна (демо без запасної)."""
    from src.agent.factory import build_llm, load_agent_config
    from src.config import load_config
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-not-a-key")
    monkeypatch.delenv("LLM_FAULTS", raising=False)
    cfg, models = load_agent_config(), load_config()
    model_cfg = models["models"][cfg["agent"]["model"]]
    llm = build_llm(cfg, models, model_cfg)
    assert isinstance(llm, FallbackLLM) and llm.secondary.name.split("/")[0] != model_cfg["id"].split("/")[0]
    monkeypatch.setenv("FALLBACK", "off")
    assert not isinstance(build_llm(cfg, models, model_cfg), FallbackLLM)


def test_eval_report_says_fallback_answered():
    """Звіт evals не бреше «Модель gpt-4o-mini», коли насправді відповідала запасна."""
    from src.agent.evals import _fallback_note
    row = lambda fb: {"result": {"meta": {"fallback_model": fb} if fb else {}}}
    assert _fallback_note([[row(None), row(None)]]) == []
    note = _fallback_note([[row("anthropic/claude-haiku-5.5"), row(None)]])[0]
    assert "claude-haiku-5.5" in note and "1 з 2" in note
