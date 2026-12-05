"""Збирання агента з конфігів: config/agent.yaml + config/models.yaml + config/rag.yaml."""

import os
from dataclasses import fields

import yaml

from src.agent.loop import Agent, Confirm, Limits
from src.agent.tools import ToolContext, load_tools
from src.config import ROOT, load_config
from src.extraction.prompts import load_prompt
from src.llm import SamplingParams, make_client
from src.tracker.service import TrackerService

MCP_TOOLS = ["get_release", "list_defects", "get_defect"]   # інструменти, які агент бере з MCP-сервера
_RETRIEVER = None  # моделі embeddings і reranker вантажаться один раз на процес
_MCP = None        # один підпроцес MCP-сервера на процес агента


def load_agent_config() -> dict:
    return yaml.safe_load((ROOT / "config" / "agent.yaml").read_text(encoding="utf-8"))


def shared_retriever():
    global _RETRIEVER
    if _RETRIEVER is None:
        from src.rag.search import Retriever
        _RETRIEVER = Retriever(yaml.safe_load((ROOT / "config" / "rag.yaml").read_text(encoding="utf-8")))
        _RETRIEVER.search("warm up", mode="hybrid_rerank", k=1)  # перший виклик повільний — не в таймауті інструмента
    return _RETRIEVER


def shared_mcp(team: str):
    global _MCP
    if _MCP is None:
        from src.agent.mcp_client import McpTracker
        _MCP = McpTracker(team, MCP_TOOLS)
    return _MCP


def close_shared() -> None:
    global _RETRIEVER, _MCP
    if _RETRIEVER is not None:
        _RETRIEVER.close()
        _RETRIEVER = None
    if _MCP is not None:
        _MCP.close()
        _MCP = None


def build_session(agent: Agent, feedback_path=None, candidates_path="default", memory: dict | None = None):
    """Сесія з пам'яттю: Conversation (стискання тією ж моделлю) + FeedbackStore (runtime/feedback.json)."""
    from src.agent.memory import CANDIDATES_PATH, FEEDBACK_PATH, Conversation, FeedbackStore, llm_summarizer
    from src.agent.session import ChatSession

    cfg = load_agent_config()
    m = {**cfg["memory"], **(memory or {})}
    conv = Conversation(llm_summarizer(agent.llm, cfg["agent"]["summary_prompt"]), budget_tokens=m["history_budget_tokens"],
                        keep_last=m["keep_last"])
    store = FeedbackStore(feedback_path or FEEDBACK_PATH, CANDIDATES_PATH if candidates_path == "default" else candidates_path,
                          max_items=m["feedback_max_items"], ttl_days=m["feedback_ttl_days"], max_lessons=m["max_lessons"])
    return ChatSession(agent, conv, store)


def build_agent(confirm: Confirm | None = None, faults: str | None = None, limits: dict | None = None,
                tracker: TrackerService | None = None, llm=None) -> Agent:
    cfg = load_agent_config()
    a = cfg["agent"]
    models = load_config()
    model_cfg = models["models"][a["model"]]
    rag = yaml.safe_load((ROOT / "config" / "rag.yaml").read_text(encoding="utf-8"))
    tools, tools_id = load_tools(a["tools"])
    via_mcp = a.get("tracker_backend", "mcp") == "mcp"
    ctx = ToolContext(tracker=tracker or TrackerService(team=a["team"]), retriever=shared_retriever(),
                      mcp=shared_mcp(a["team"]) if via_mcp else None,
                      min_rerank_score=rag["answer"]["min_rerank_score"], top_k=rag["search"]["top_k"])
    known = {f.name for f in fields(Limits)}
    lim = Limits(**{k: v for k, v in {**cfg["limits"], **(limits or {})}.items() if k in known})
    prompt = load_prompt(a["system_prompt"])
    if llm is None:
        llm = make_client(model_cfg, models)
        if os.getenv("LLM_FAULTS"):           # кейс 4: імітація збою провайдера (src/llm/faults.py)
            from src.llm.faults import FaultyLLM
            llm = FaultyLLM(llm, os.environ["LLM_FAULTS"])
    return Agent(llm, tools, ctx, prompt, lim,
                 SamplingParams(**a["sampling"], max_tokens=a["max_tokens"]), model_cfg["price_per_1m_tokens"],
                 confirm=confirm, faults=faults,
                 meta={"model": model_cfg["id"], "prompt": prompt.id, "prompt_sha": prompt.sha, "tools": tools_id,
                       "tracker_backend": "mcp" if via_mcp else "local"})
