"""DP-3: the LLM may only phrase numbers we computed. Tested with LangChain's fake model,
so no Ollama is needed and the tests are deterministic."""
from decimal import Decimal

from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.runnables import RunnableLambda

from agents.competitive import llm as edge

FACTS = {"product": "Sunflower Oil 1L", "competitor": "the discounter", "gap_pct": "12.58", "days": "12",
         "their_price": "1.59", "their_pack": "1l", "our_price": "1.79", "option": "HOLD",
         "new_price": "1.79", "horizon": "28", "margin_p50": "478.46", "margin_p10": "478.46",
         "margin_p90": "478.46", "hold_margin_p50": "478.46"}


def fake(text: str) -> FakeListChatModel:
    return FakeListChatModel(responses=[text])


def test_grounded_text_passes():
    ok, unknown = edge.is_grounded("The discounter is 12.58% cheaper on Sunflower Oil 1L at £1.59.", FACTS)
    assert ok and not unknown


def test_invented_number_fails():
    ok, unknown = edge.is_grounded("Cut to £1.49 to win 20% more sales.", FACTS)
    assert not ok and unknown == {Decimal("1.49"), Decimal("20")}


def test_no_llm_uses_template():
    text, source, log = edge.explain(FACTS, None, "none", calls_left=5)
    assert source == "template" and log is None and "12.58%" in text


def test_grounded_llm_answer_is_used_and_logged():
    text, source, log = edge.explain(FACTS, fake("The discounter has been 12.58% cheaper for 12 days; "
                                                 "we recommend holding at £1.79 (estimated margin £478.46)."),
                                     "fake", calls_left=5)
    assert source == "llm" and log["status"] == "OK" and "12.58%" in text
    assert log["prompt_id"] == "competitive_explain_v1" and len(log["prompt_hash"]) == 16


def test_ungrounded_llm_answer_falls_back_to_template():
    text, source, log = edge.explain(FACTS, fake("Drop the price to £0.99 immediately."), "fake", calls_left=5)
    assert source == "template" and log["status"] == "UNGROUNDED" and "0.99" in log["error"]
    assert text == edge.narrator.template_narrative(FACTS)


def test_budget_exhausted_skips_llm():
    _, source, log = edge.explain(FACTS, fake("anything"), "fake", calls_left=0)
    assert source == "template" and log["status"] == "SKIPPED_BUDGET"


def test_llm_error_falls_back_to_template():
    def boom(_):
        raise ConnectionError("ollama went away")
    _, source, log = edge.explain(FACTS, RunnableLambda(boom), "fake", calls_left=3)
    assert source == "template" and log["status"] == "ERROR" and "went away" in log["error"]


def test_make_llm_off_when_disabled(monkeypatch):
    monkeypatch.setenv("LLM_ENABLED", "false")
    edge.get_settings.cache_clear()
    try:
        model, reason = edge.make_llm()
        assert model is None and "LLM_ENABLED" in reason
    finally:
        edge.get_settings.cache_clear()


def test_make_llm_off_when_unreachable(monkeypatch):
    monkeypatch.setenv("LLM_ENABLED", "true")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://127.0.0.1:1")
    edge.get_settings.cache_clear()
    try:
        model, reason = edge.make_llm()
        assert model is None and "not reachable" in reason
    finally:
        edge.get_settings.cache_clear()
