"""The facts an explanation may use, and the deterministic template explanation.

The template uses ONLY numbers the engine computed, so it is grounded by construction (DP-3).
It is the fallback whenever the LLM (agents/competitive/llm.py) is off or not trusted.
"""
from typing import Any

COMPETITOR_NAMES = {"DISC": "the discounter", "MAIN": "the mainstream rival"}


def facts_for(item: dict[str, Any], horizon_days: int) -> dict[str, str]:
    """The exact strings the narrative may use. Shared by the template and the LLM prompt."""
    chosen = item["chosen"]
    hold = next(o for o in item["options"] if o.name == "HOLD")
    unit = item["unit"]
    facts = {
        "product": item["name"],
        "competitor": COMPETITOR_NAMES.get(item["competitor_id"], item["competitor_id"]),
        "gap_pct": f"{item['gap_pct']}",
        "days": f"{item['persist_days']}",
        "their_price": f"{item['their_price']}",
        "their_pack": f"{item['their_pack'].normalize()}{unit}",
        "our_price": f"{item['our_price']}",
        "option": chosen.name,
        "new_price": f"{chosen.new_price}",
        "horizon": f"{horizon_days}",
        "margin_p50": f"{chosen.gross_margin[1]}",
        "margin_p10": f"{chosen.gross_margin[0]}",
        "margin_p90": f"{chosen.gross_margin[2]}",
        "hold_margin_p50": f"{hold.gross_margin[1]}",
    }
    erosion = item.get("hold_weekly_erosion_pct")
    if erosion is not None and float(erosion) > 0:
        facts["hold_weekly_erosion_pct"] = f"{erosion}"
    return facts


def template_narrative(f: dict[str, str]) -> str:
    action = ("hold our price" if f["option"] == "HOLD"
              else f"{f['option'].lower()} at £{f['new_price']}")
    text = (f"{f['product']}: {f['competitor']} has been {f['gap_pct']}% cheaper per unit for "
            f"{f['days']} days (£{f['their_price']} for {f['their_pack']} vs our £{f['our_price']}). "
            f"Recommendation: {action}. Estimated gross margin over {f['horizon']} days: £{f['margin_p50']}")
    if f["option"] == "HOLD":
        if f.get("hold_weekly_erosion_pct"):
            text += (f" (assumes {f['hold_weekly_erosion_pct']}% weekly volume erosion "
                     "while the rival stays cheaper)")
        else:
            text += " (assumes current volumes continue)"
    else:
        text += (f" (range £{f['margin_p10']} to £{f['margin_p90']}), "
                 f"vs £{f['hold_margin_p50']} if we hold")
    return text + "."
