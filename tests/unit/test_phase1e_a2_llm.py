"""Phase 1E-A2 failing-first unit tests for P2 authoritative explanation safety."""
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
    assert out == narrator.template_narrative(facts)


def test_reproduces_raise_price_and_negated_match():
    _assert_rejected(_facts("HOLD"), "Raise the price now.")
    _assert_rejected(_facts("HOLD"), "Increase our shelf price to recover margin.")
    _assert_rejected(_facts("MATCH"), "Do not match the competitor.")
    _assert_rejected(_facts("MATCH"), "Never match their £0.89 price.")
    _assert_rejected(_facts("MATCH"), "Don't lower the price today.")


def test_rejects_double_negatives_reversed_direction_and_unsupported_claims():
    _assert_rejected(_facts("HOLD"), "We should not avoid holding our price.")
    _assert_rejected(_facts("MATCH"), "The discounter is 11.24% cheaper than us.")
    _assert_rejected(_facts("MATCH"), "Matching will double our sales and beat all targets.")
    _assert_rejected(_facts("BEAT"), "Wait before changing price; consider holding or matching.")
    _assert_rejected(_facts("HOLD"), "Keep our price. Actually, hike it instead.")
