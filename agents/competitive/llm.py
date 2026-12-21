"""The LLM edge (DP-3): LangChain → local Ollama model writes optional wording.

Safety net: the LLM never computes anything and is never authoritative. We verify both:
1. Groundedness: every number in the LLM answer appears in the computed facts.
2. Semantics: no action reversal (e.g. HOLD vs MATCH), no invented certainty language,
   and no swapped numbers bound to wrong units/labels.
If either check fails, Ollama is off, or the per-run budget is spent, we use the
deterministic template instead.
"""
import hashlib
import re
import time
from decimal import Decimal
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

_CERTAINTY_RE = re.compile(
    r"\b(guarantee[sd]?|definitely|certainly|100%\s+certain|no\s+risk|risk[- ]free|"
    r"proven\s+to|sure\s+to|always\s+earns?|will\s+certainly)\b",
    re.IGNORECASE,
)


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
    return {Decimal(n).normalize() for n in NUMBER.findall(text)}


def is_grounded(text: str, facts: dict[str, str]) -> tuple[bool, set[Decimal]]:
    """Every number in `text` must appear in the facts (product names included)."""
    allowed = set().union(*(_numbers(v) for v in facts.values()))
    unknown = _numbers(text) - allowed
    return not unknown, unknown


def verify_semantics(text: str, facts: dict[str, str]) -> tuple[bool, list[str]]:
    """Reject paraphrases that reverse the action, invent certainty, or swap existing numbers."""
    issues: list[str] = []
    lower = text.lower()
    option = facts.get("option", "").upper()

    # 1. Invented certainty
    if _CERTAINTY_RE.search(text):
        issues.append("invented certainty phrasing detected")

    # 2. Action reversal
    rec_clause = re.search(
        r"(?:recommend|suggest|should|action[:\s]+)\s+([^.;]{0,50})", lower
    )
    clause = rec_clause.group(1) if rec_clause else ""
    if option == "HOLD" and clause:
        if re.search(r"\b(match(?:ing)?|cut(?:ting)?|lower(?:ing)?|drop(?:ping)?|beat(?:ing)?)\b", clause):
            issues.append(f"action reversal: facts say HOLD but text says {clause!r}")
    elif option == "MATCH" and clause:
        if re.search(r"\b(hold(?:ing)?|keep(?:ing)?|beat(?:ing)?)\b", clause):
            issues.append(f"action reversal: facts say MATCH but text says {clause!r}")
    elif option == "BEAT" and clause:
        if re.search(r"\b(hold(?:ing)?|keep(?:ing)?|match(?:ing)?)\b", clause):
            issues.append(f"action reversal: facts say BEAT but text says {clause!r}")

    # 3. Swapped existing numbers (unit/role swaps)
    gap = facts.get("gap_pct", "")
    days = facts.get("days", "")
    if gap and days and Decimal(gap) != Decimal(days):
        if re.search(rf"\b{re.escape(gap)}\s+days?\b", lower):
            issues.append(f"swapped number: gap_pct {gap} used as days")
        if re.search(rf"\b{re.escape(days)}\s*%", lower):
            issues.append(f"swapped number: days {days} used as percentage")

    margin_p50 = facts.get("margin_p50", "")
    hold_p50 = facts.get("hold_margin_p50", "")
    if option != "HOLD" and margin_p50 and hold_p50 and Decimal(margin_p50) != Decimal(hold_p50):
        if re.search(rf"£?\s*{re.escape(margin_p50)}\s+if\s+we\s+hold", lower):
            issues.append("swapped number: selected margin attributed to HOLD")
        if re.search(rf"estimated\s+(?:gross\s+)?(?:margin|profit)?\s*[:\s]*£?\s*{re.escape(hold_p50)}\s+vs\s+£?\s*{re.escape(margin_p50)}\s+if\s+we\s+hold", lower):
            issues.append("swapped number: HOLD and selected margins reversed")

    our_p = facts.get("our_price", "")
    their_p = facts.get("their_price", "")
    if our_p and their_p and Decimal(our_p) != Decimal(their_p):
        if re.search(rf"\bour\s+(?:price\s+)?£\s*{re.escape(their_p)}\b", lower):
            issues.append("swapped number: competitor price labelled as our price")

    return not issues, issues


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
    sem_ok, sem_issues = verify_semantics(text, facts)
    if not sem_ok:
        return template, "template", {**log, "status": "UNGROUNDED",
                                      "error": "semantic check failed: " + "; ".join(sem_issues)}
    return text, "llm", {**log, "status": "OK"}
