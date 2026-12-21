"""Phase 1E-A1 failing-first unit tests for P2 LLM semantic reliability."""
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from agents.competitive import llm as llm_edge, narrator


def _facts(option: str = "HOLD") -> dict[str, str]:
    new_price = {"HOLD": "0.99", "MATCH": "0.89", "BEAT": "0.79"}[option]
    margin = {"HOLD": "554.00", "MATCH": "853.00", "BEAT": "910.00"}[option]
    return {
        "product": "Milk Chocolate Bar 100g",
        "competitor": "the discounter",
        "gap_pct": "11.24",
        "gap_direction": "our_unit_price_above_rival_pct",
        "gap_threshold_pct": "6.0",
        "competitor_discount_pct": "10.10",
        "days": "8",
        "their_price": "0.89",
        "their_pack": "0.1kg",
        "our_price": "0.99",
        "our_pack": "0.1kg",
        "option": option,
        "new_price": new_price,
        "horizon": "28",
        "margin_p50": margin,
        "margin_p10": "500.00" if option != "HOLD" else "554.00",
        "margin_p90": "1040.00" if option != "HOLD" else "554.00",
        "hold_margin_p50": "554.00",
    }


def _assert_rejected(facts: dict[str, str], text: str) -> None:
    out, source, log = llm_edge.explain(
        facts, FakeListChatModel(responses=[text]), "fake", calls_left=5
    )
    assert source == "template", f"expected template fallback for {text!r}, got llm"
    assert log is not None and log["status"] == "UNGROUNDED"
    if "product" in facts:
        assert out == narrator.template_narrative(facts)
    else:
        assert facts["option"] in out


def test_reproduces_hold_contradicted_without_intro_verb():
    _assert_rejected({"option": "HOLD"}, "Cut the price now.")
    _assert_rejected(_facts("HOLD"), "Cut the price now.")
    _assert_rejected(_facts("HOLD"), "Lower our shelf price to £0.89 immediately.")


def test_rejects_match_and_beat_contradictions_without_intro_verb():
    _assert_rejected(_facts("MATCH"), "Hold our price at £0.99 for now.")
    _assert_rejected(_facts("MATCH"), "Keep prices unchanged.")
    _assert_rejected(_facts("BEAT"), "Match their price at £0.89.")
    _assert_rejected(_facts("BEAT"), "Maintain £0.99.")


def test_rejects_contradictory_multi_sentence_and_ambiguous_actions():
    _assert_rejected(
        _facts("HOLD"),
        "Hold our price at £0.99. On second thought, cut the price to £0.89.",
    )
    _assert_rejected(
        _facts("MATCH"),
        "We could either hold at £0.99 or match at £0.89.",
    )


def test_rejects_reversed_monetary_values_certainty_and_profit_attribution():
    # Reversed P10/P90
    _assert_rejected(
        _facts("MATCH"),
        "Match at £0.89 with estimated range £1040.00 to £500.00.",
    )
    # Unsupported certainty
    _assert_rejected(
        _facts("MATCH"),
        "Match at £0.89; this will definitely earn £853.00 profit.",
    )
    # Incorrect profit attribution (shelf price cited as profit/margin)
    _assert_rejected(
        _facts("MATCH"),
        "Match at £0.89 for an estimated profit of £0.89.",
    )
    # Reversed HOLD vs MATCH margins
    _assert_rejected(
        _facts("MATCH"),
        "Match at £0.89 for estimated margin £554.00 compared with £853.00 if we hold.",
    )
