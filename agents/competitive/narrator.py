"""The facts an explanation may use, and the deterministic template explanation.

The template uses ONLY numbers the engine computed, so it is grounded by construction (DP-3).
It uses one consistent gap direction everywhere: our unit price premium ABOVE rival unit price,
and separately states the competitor's discount from our unit price.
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
        "gap_direction": "our_unit_price_above_rival_pct",
        "gap_threshold_pct": f"{item.get('gap_threshold_pct', '6.0')}",
        "competitor_discount_pct": f"{item.get('competitor_discount_pct', '')}",
        "days": f"{item['persist_days']}",
        "their_price": f"{item['their_price']}",
        "their_pack": f"{item['their_pack'].normalize()}{unit}",
        "our_price": f"{item['our_price']}",
        "our_pack": f"{item['our_pack'].normalize()}{unit}",
        "option": chosen.name,
        "new_price": f"{chosen.new_price}",
        "horizon": f"{horizon_days}",
        "margin_p50": f"{chosen.gross_margin[1]}",
        "margin_p10": f"{chosen.gross_margin[0]}",
        "margin_p90": f"{chosen.gross_margin[2]}",
        "hold_margin_p50": f"{hold.gross_margin[1]}",
    }
    if not facts["competitor_discount_pct"]:
        del facts["competitor_discount_pct"]
    if item.get("days_at_or_above_threshold") is not None:
        facts["days_at_or_above_threshold"] = f"{item['days_at_or_above_threshold']}"
    if chosen.sku_gross_margin is not None:
        facts["sku_profit_p50"] = f"{chosen.sku_gross_margin[1]}"
    if chosen.halo_contribution is not None and chosen.halo_contribution[1] != 0:
        facts["halo_contribution_p50"] = f"{chosen.halo_contribution[1]}"
    erosion = item.get("hold_weekly_erosion_pct")
    if erosion is not None and float(erosion) > 0:
        facts["hold_weekly_erosion_pct"] = f"{erosion}"
    return facts


def template_narrative(f: dict[str, str]) -> str:
    action = ("hold our price" if f["option"] == "HOLD"
              else f"{f['option'].lower()} at £{f['new_price']}")
    our_pack = f" for {f['our_pack']}" if f.get("our_pack") else ""
    disc_part = (f"; {f['competitor']} is {f['competitor_discount_pct']}% below our unit price"
                 if f.get("competitor_discount_pct") else "")
    threshold_part = (f"the {f['gap_threshold_pct']}% threshold"
                      if f.get("gap_threshold_pct") else "the threshold")
    text = (
        f"{f['product']}: our unit price is {f['gap_pct']}% above {f['competitor']} "
        f"(our £{f['our_price']}{our_pack} vs £{f['their_price']} for {f['their_pack']}{disc_part}). "
        f"Gap has met or exceeded {threshold_part} for {f['days']} consecutive days. "
        f"Recommendation: {action}. "
        f"Estimated conditional model gross margin over {f['horizon']} days: £{f['margin_p50']}"
    )
    if f["option"] == "HOLD":
        if f.get("hold_weekly_erosion_pct"):
            text += (f" (assumes {f['hold_weekly_erosion_pct']}% weekly volume erosion "
                     "while the rival stays cheaper)")
        else:
            text += " (assumes current volumes continue)"
    else:
        text += (f" (P10–P90 scenario range £{f['margin_p10']} to £{f['margin_p90']}), "
                 f"vs £{f['hold_margin_p50']} if we hold")
        if f.get("halo_contribution_p50") and f.get("sku_profit_p50"):
            text += (f" [SKU profit £{f['sku_profit_p50']} + assumed basket halo "
                     f"£{f['halo_contribution_p50']}]")
    return text + "."
