"""The LLM edge (DP-3): LangChain → local Ollama model writes optional supplementary wording.

The deterministic template (`narrator.template_narrative`) is always the authoritative
recommendation. Optional LLM prose is accepted ONLY if:
1. Groundedness: every number in the LLM answer appears in the computed facts.
2. Sentence-level semantic verification: no sentence contradicts `facts["option"]`
   (with or without an introductory verb like "recommend"), no mixed/ambiguous action
   polarities across clauses or sentences, no invented certainty, no reversed P10/P90
   ranges, no reversed HOLD vs selected margins, and no unit-price-as-profit attribution.
If semantics cannot be verified reliably, we fail closed to the deterministic template.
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
SENTENCE_SPLIT = re.compile(r"(?<=[.!?;])\s+")

_CERTAINTY_RE = re.compile(
    r"\b(guarantee[sd]?|definitely|certainly|100%\s+certain|no\s+risk|risk[- ]free|"
    r"proven\s+to|sure\s+to|always\s+earns?|will\s+certainly|will\s+(?:definitely\s+)?earn)\b",
    re.IGNORECASE,
)

# Sentence-level action polarity detectors (work with OR without introductory verbs)
_ACTION_PATTERNS: dict[str, re.Pattern[str]] = {
    "HOLD": re.compile(
        r"\b(hold(?:ing)?|keep(?:ing)?\s+(?:our|the)?\s*price|keep(?:ing)?\s+prices?\s+unchanged|"
        r"maintain(?:ing)?|stay(?:ing)?\s+at|no\s+price\s+change|leave\s+(?:the\s+)?price)\b",
        re.IGNORECASE,
    ),
    "MATCH": re.compile(
        r"\b(match(?:ing)?|align(?:ing)?\s+with|meet(?:ing)?\s+(?:their|the)\s+price)\b",
        re.IGNORECASE,
    ),
    "BEAT": re.compile(
        r"\b(beat(?:ing)?|undercut(?:ting)?|go(?:ing)?\s+below|lower\s+below)\b",
        re.IGNORECASE,
    ),
    "CUT": re.compile(
        r"\b(cut(?:ting)?|lower(?:ing)?|drop(?:ping)?|reduc(?:e|ing)|slash(?:ing)?|decreas(?:e|ing))\s+"
        r"(?:our\s+|the\s+|shelf\s+)?(?:price|it)\b|"
        r"^\s*(?:cut|lower|drop|reduce|slash)\b",
        re.IGNORECASE,
    ),
}

_RANGE_RE = re.compile(r"range\s*£?\s*(\d+(?:\.\d+)?)\s*(?:to|-|–)\s*£?\s*(\d+(?:\.\d+)?)", re.IGNORECASE)
_PROFIT_PRICE_RE = re.compile(
    r"(?:profit|margin)\s+(?:of\s+|is\s+|at\s+)?£\s*(\d+(?:\.\d+)?)", re.IGNORECASE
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
    allowed = set().union(*(_numbers(v) for v in facts.values())) if facts else set()
    unknown = _numbers(text) - allowed
    return not unknown, unknown


def _compatible_polarities(option: str) -> set[str]:
    if option == "HOLD":
        return {"HOLD"}
    if option == "MATCH":
        return {"MATCH", "CUT"}
    if option == "BEAT":
        return {"BEAT", "CUT"}
    return {option} if option else set()


def verify_semantics(text: str, facts: dict[str, str]) -> tuple[bool, list[str]]:
    """Sentence-level semantic verification (fail closed to template on any ambiguity or conflict)."""
    issues: list[str] = []
    lower = text.lower()
    option = facts.get("option", "").upper().strip()
    allowed_polarities = _compatible_polarities(option)

    # 1. Invented certainty
    if _CERTAINTY_RE.search(text):
        issues.append("invented certainty phrasing detected")

    # 2. Ambiguous hedging between actions (e.g. "either hold or match", "hold or cut")
    if re.search(r"\beither\b.+\bor\b", lower) or re.search(
        r"\b(hold|match|beat|cut|lower)\b\s+(?:at\s+£?\d+(?:\.\d+)?\s+)?or\s+\b(hold|match|beat|cut|lower)\b",
        lower,
    ):
        issues.append("ambiguous action alternatives detected")

    # 3. Classify EVERY sentence independently (works with OR without intro verbs)
    seen_polarities: set[str] = set()
    for sentence in [s.strip() for s in SENTENCE_SPLIT.split(text) if s.strip()]:
        sent_pols: set[str] = set()
        for label, pat in _ACTION_PATTERNS.items():
            if pat.search(sentence):
                # Do not treat comparative baseline clauses like "vs £554 if we hold" as HOLD directive
                if label == "HOLD" and re.search(r"\b(vs|compared\s+with|if\s+we)\s+(?:£?\d+(?:\.\d+)?\s+)?(?:if\s+we\s+)?hold\b", sentence, re.IGNORECASE):
                    continue
                sent_pols.add(label)
        if not sent_pols:
            continue
        seen_polarities.update(sent_pols)
        contradictions = sent_pols - allowed_polarities
        if option and contradictions:
            issues.append(
                f"action contradiction: facts say {option} but sentence {sentence!r} implies {sorted(contradictions)}"
            )

    if len(seen_polarities) > 1 and "HOLD" in seen_polarities and (seen_polarities & {"MATCH", "BEAT", "CUT"}):
        issues.append(f"contradictory multiple action polarities: {sorted(seen_polarities)}")

    # 4. Reversed P10/P90 monetary range
    for lo_s, hi_s in _RANGE_RE.findall(text):
        if Decimal(lo_s) > Decimal(hi_s):
            issues.append(f"reversed monetary range: {lo_s} > {hi_s}")

    # 5. Swapped existing numbers (unit/role swaps)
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
        if re.search(
            rf"(?:estimated\s+)?(?:gross\s+)?(?:margin|profit)?\s*[:\s]*£?\s*{re.escape(hold_p50)}\s+"
            rf"(?:vs|compared\s+with)\s+£?\s*{re.escape(margin_p50)}\s+if\s+we\s+hold",
            lower,
        ):
            issues.append("swapped number: HOLD and selected margins reversed")

    our_p = facts.get("our_price", "")
    their_p = facts.get("their_price", "")
    new_p = facts.get("new_price", "")
    if our_p and their_p and Decimal(our_p) != Decimal(their_p):
        if re.search(rf"\bour\s+(?:price\s+)?£\s*{re.escape(their_p)}\b", lower):
            issues.append("swapped number: competitor price labelled as our price")

    # 6. Incorrect profit attribution (unit shelf price quoted as profit/margin)
    unit_prices = {
        Decimal(p).normalize() for p in (our_p, their_p, new_p) if p
    }
    margin_vals = {
        Decimal(m).normalize() for m in (margin_p50, hold_p50, facts.get("margin_p10", ""), facts.get("margin_p90", "")) if m
    }
    for m_val in _PROFIT_PRICE_RE.findall(text):
        dv = Decimal(m_val).normalize()
        if dv in unit_prices and dv not in margin_vals:
            issues.append(f"unit price £{m_val} attributed as profit/margin")

    return not issues, issues


def _safe_template(facts: dict[str, str]) -> str:
    try:
        return narrator.template_narrative(facts)
    except KeyError:
        opt = facts.get("option", "HOLD")
        return f"Recommendation: {opt} (authoritative deterministic fallback)."


def explain(facts: dict[str, str], llm: BaseChatModel | None, model_name: str,
            calls_left: int) -> tuple[str, str, dict[str, Any] | None]:
    """Returns (narrative, narrative_source, llm_log_row or None)."""
    template = _safe_template(facts)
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
