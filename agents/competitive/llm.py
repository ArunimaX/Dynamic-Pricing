"""The LLM edge (DP-3): LangChain → local Ollama model writes the explanation text.

LangChain vs LangGraph, in one line each:
- LangChain gives a common interface to LLMs (`ChatOllama`, `ChatAnthropic` … all have
  `.invoke(messages)`), plus prompt templates that fill in variables.
- LangGraph wires steps (nodes) into a graph with shared state. Our graph calls this
  LangChain code from its `explain` node.

Safety net: the LLM never computes anything. We give it the numbers, then check that
every number in its answer is one we gave it (groundedness). If the check fails, Ollama
is off, or the per-run budget is spent, we use the deterministic template instead.
"""
import hashlib
import re
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import httpx
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.prompts import ChatPromptTemplate

from agents.competitive import narrator
from infra.settings import get_settings

PROMPT_ID = "competitive_explain_v1"
PROMPT_PATH = Path(__file__).resolve().parents[2] / "prompts" / f"{PROMPT_ID}.md"
NUMBER = re.compile(r"\d+(?:\.\d+)?")


def load_prompt() -> tuple[ChatPromptTemplate, str]:
    raw = PROMPT_PATH.read_text(encoding="utf-8")
    system, human = raw.split("### human", 1)
    system = system.replace("### system", "").strip()
    prompt = ChatPromptTemplate.from_messages([("system", system), ("human", human.strip())])
    return prompt, hashlib.sha256(raw.encode()).hexdigest()[:16]


def make_llm() -> tuple[BaseChatModel | None, str]:
    """Return (chat model, reason). None if disabled, unreachable or model not pulled."""
    s = get_settings()
    if not s.llm_enabled:
        return None, "LLM_ENABLED=false"
    try:
        tags = httpx.get(f"{s.ollama_base_url}/api/tags", timeout=2.0).json()
    except Exception:
        return None, f"Ollama not reachable at {s.ollama_base_url}"
    names = {m.get("name", "") for m in tags.get("models", [])}
    if not any(n == s.ollama_model or n.startswith(s.ollama_model + ":") for n in names):
        return None, f"model {s.ollama_model} not pulled (run: ollama pull {s.ollama_model})"
    from langchain_ollama import ChatOllama   # imported lazily: only needed when Ollama is up
    llm = ChatOllama(model=s.ollama_model, base_url=s.ollama_base_url, temperature=0, num_predict=180,
                     client_kwargs={"timeout": s.llm_timeout_seconds})
    return llm, "ok"


def _numbers(text: str) -> set[Decimal]:
    out = set()
    for n in NUMBER.findall(text):
        try:
            out.add(Decimal(n).normalize())
        except InvalidOperation:
            pass
    return out


def is_grounded(text: str, facts: dict[str, str]) -> tuple[bool, set[Decimal]]:
    """Every number in `text` must appear in the facts (product names included)."""
    allowed = set().union(*(_numbers(v) for v in facts.values()))
    unknown = _numbers(text) - allowed
    return not unknown, unknown


def explain(facts: dict[str, str], llm: BaseChatModel | None, model_name: str,
            calls_left: int) -> tuple[str, str, dict[str, Any] | None]:
    """Returns (narrative, narrative_source, llm_log_row or None)."""
    template = narrator.template_narrative(facts)
    if llm is None:
        return template, "template", None
    prompt, prompt_hash = load_prompt()
    log = {"agent": "competitive", "prompt_id": PROMPT_ID, "prompt_hash": prompt_hash, "model": model_name,
           "input_tokens": None, "output_tokens": None, "latency_ms": 0, "output": None, "error": None}
    if calls_left <= 0:
        return template, "template", {**log, "status": "SKIPPED_BUDGET"}
    facts_block = "\n".join(f"- {k}: {v}" for k, v in facts.items())
    t0 = time.perf_counter()
    try:
        msg = (prompt | llm).invoke({"facts_block": facts_block})
    except Exception as exc:
        return template, "template", {**log, "status": "ERROR", "error": str(exc)[:500],
                                      "latency_ms": int((time.perf_counter() - t0) * 1000)}
    text = str(msg.content).strip()
    usage = getattr(msg, "usage_metadata", None) or {}
    log.update(latency_ms=int((time.perf_counter() - t0) * 1000), output=text[:2000],
               input_tokens=usage.get("input_tokens"), output_tokens=usage.get("output_tokens"))
    grounded, unknown = is_grounded(text, facts)
    if not grounded or not text:
        return template, "template", {**log, "status": "UNGROUNDED",
                                      "error": f"numbers not in facts: {sorted(map(str, unknown))}"}
    return text, "llm", {**log, "status": "OK"}
