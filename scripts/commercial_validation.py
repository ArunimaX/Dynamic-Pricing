"""Read-only commercial policy validation and decision economics report (Phase 2A-BV).

Reuses `agents.competitive.graph.compute_node`, `engines.competitive`, and
`engines.commercial_economics` directly. Never modifies the database or `policy/*.json`.

Usage:
    python -m scripts.commercial_validation --as-of 2026-11-29 --out-md report.md --out-json report.json
"""
import argparse
from collections import Counter
from copy import deepcopy
from datetime import date
from decimal import Decimal
import json
from pathlib import Path
from typing import Any

from agents.competitive import data, graph
from engines import commercial_economics as econ
from engines import competitive as comp_eng
from infra.db import get_engine
from infra.settings import REPO_ROOT, get_settings
from policy import load_policy_snapshot

ASSUMPTIONS_PATH = REPO_ROOT / "policy" / "commercial_assumptions.v1.json"


def _load_assumptions() -> dict[str, Any]:
    return json.loads(ASSUMPTIONS_PATH.read_text(encoding="utf-8"))


def _run_policy(gathered: dict[str, Any], policy: dict[str, Any], as_of: date) -> dict[str, Any]:
    return graph.compute_node({"gathered": gathered, "policy": policy, "as_of": as_of})


def _decimal_str(val: Decimal | None, places: str = "0.0001") -> str | None:
    if val is None:
        return None
    return str(val.quantize(Decimal(places)))


def _exact_gap_pct(our_price: Decimal, our_pack: Decimal, comp_price: Decimal, comp_pack: Decimal) -> Decimal:
    num = Decimal("100") * (our_price * comp_pack - comp_price * our_pack)
    den = comp_price * our_pack
    return (num / den).quantize(Decimal("0.00001"))


def _build_candidate_rows(
    gathered: dict[str, Any],
    base_result: dict[str, Any],
    policy: dict[str, Any],
) -> list[dict[str, Any]]:
    prod_map = {p["sku"]: p for p in gathered["products"]}
    rows: list[dict[str, Any]] = []
    halo = Decimal(str(policy["kvi_halo_margin_per_extra_unit_gbp"]))
    for cand in sorted(base_result["candidates"], key=lambda c: c["sku"]):
        sku = cand["sku"]
        prod = prod_map[sku]
        opts_by_name = {o.name: o for o in cand["options"]}
        hold = opts_by_name["HOLD"]
        option_rows = []
        for opt in cand["options"]:
            checks = cand["checks"].get(opt.name, [])
            feasible = all(r.passed for r in checks)
            ev = econ.evaluate_option_economics(
                sku=sku,
                option_name=opt.name,
                current_price=prod["our_price"],
                proposed_price=opt.new_price,
                unit_cost=prod["cost"],
                hold_expected_units=hold.units[1],
                proposed_expected_units=opt.units[1],
                assumed_halo_per_extra_unit=halo if prod["is_kvi"] else Decimal("0"),
                feasible=feasible,
                horizon_days=int(policy["horizon_days"]),
            )
            option_rows.append({
                "option_name": opt.name,
                "price": str(opt.new_price),
                "feasible": feasible,
                "expected_units_p50": str(ev.proposed_expected_units),
                "incremental_units_p50": str(ev.incremental_units),
                "delta_sku_gm": str(ev.delta_sku_gm) if ev.delta_sku_gm is not None else None,
                "delta_halo_contribution": (
                    str(ev.delta_halo_contribution) if ev.delta_halo_contribution is not None else None
                ),
                "delta_total_contribution": (
                    str(ev.delta_total_contribution) if ev.delta_total_contribution is not None else None
                ),
                "break_even_halo_per_unit": (
                    str(ev.break_even_halo_per_unit) if ev.break_even_halo_per_unit is not None else None
                ),
                "classification": ev.classification.value,
                "estimate_kind": ev.estimate_kind.value,
                "mc_margin_p10_gbp": str(opt.gross_margin[0]),
                "mc_margin_p50_gbp": str(opt.gross_margin[1]),
                "mc_margin_p90_gbp": str(opt.gross_margin[2]),
                "mc_delta_p50_vs_hold_gbp": str(opt.gross_margin[1] - hold.gross_margin[1]),
            })

        raw_gap = _exact_gap_pct(
            prod["our_price"],
            prod["pack_size"],
            cand["their_price"],
            cand["their_pack"],
        )
        rows.append({
            "sku": sku,
            "name": prod["name"],
            "category": prod["category"],
            "is_kvi": bool(prod["is_kvi"]),
            "competitor_id": cand["competitor_id"],
            "our_price": str(prod["our_price"]),
            "our_pack": str(prod["pack_size"]),
            "comp_price": str(cand["their_price"]),
            "comp_pack": str(cand["their_pack"]),
            "unit_cost": str(prod["cost"]),
            "gap_pct_v1_display": str(cand["gap_pct"]),
            "gap_pct_exact_raw": str(raw_gap),
            "persist_days": int(cand["persist_days"]),
            "chosen": cand["chosen"].name,
            "depends_on_halo": bool(cand.get("depends_on_unvalidated_assumption", False)),
            "options": option_rows,
        })
    return rows


def _halo_switch_sweep(
    gathered: dict[str, Any],
    base_policy: dict[str, Any],
    as_of: date,
) -> dict[str, Any]:
    baseline_choices = {
        c["sku"]: c["chosen"].name
        for c in _run_policy(gathered, base_policy, as_of)["candidates"]
    }
    first_match_halo: dict[str, str | None] = {sku: None for sku in sorted(baseline_choices)}
    steps = []
    for pence in range(0, 61):
        halo_val = Decimal(pence) / Decimal("100")
        p = deepcopy(base_policy)
        p["kvi_halo_margin_per_extra_unit_gbp"] = float(halo_val)
        res = _run_policy(gathered, p, as_of)
        choices = {c["sku"]: c["chosen"].name for c in res["candidates"]}
        counts = Counter(choices.values())
        for sku, ch in choices.items():
            if ch == "MATCH" and first_match_halo.get(sku) is None:
                first_match_halo[sku] = str(halo_val)
        if pence in (0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 60):
            steps.append({
                "halo_gbp": str(halo_val),
                "HOLD": counts.get("HOLD", 0),
                "MATCH": counts.get("MATCH", 0),
                "BEAT": counts.get("BEAT", 0),
            })
    return {
        "grid_min_gbp": "0.00",
        "grid_max_gbp": "0.60",
        "grid_step_gbp": "0.01",
        "operational_switch_to_match_gbp": {
            k: v for k, v in first_match_halo.items() if v is not None
        },
        "summary_steps": steps,
    }


def _joint_halo_erosion_sweep(
    gathered: dict[str, Any],
    base_policy: dict[str, Any],
    as_of: date,
) -> list[dict[str, Any]]:
    rows = []
    for halo in (0.0, 0.15, 0.30, 0.45):
        for erosion in (0.0, 1.0, 2.0, 5.0):
            p = deepcopy(base_policy)
            p["kvi_halo_margin_per_extra_unit_gbp"] = halo
            p["hold_weekly_erosion_pct"] = erosion
            res = _run_policy(gathered, p, as_of)
            counts = Counter(c["chosen"].name for c in res["candidates"])
            rows.append({
                "halo_gbp": f"{halo:.2f}",
                "hold_weekly_erosion_pct": f"{erosion:.1f}",
                "HOLD": counts.get("HOLD", 0),
                "MATCH": counts.get("MATCH", 0),
                "BEAT": counts.get("BEAT", 0),
                "match_skus": sorted(c["sku"] for c in res["candidates"] if c["chosen"].name == "MATCH"),
                "beat_skus": sorted(c["sku"] for c in res["candidates"] if c["chosen"].name == "BEAT"),
            })
    return rows


def _elasticity_sweep(
    gathered: dict[str, Any],
    base_policy: dict[str, Any],
    as_of: date,
) -> list[dict[str, Any]]:
    rows = []
    for mult in (1.0, 1.4, 1.8, 2.2, 2.6):
        p = deepcopy(base_policy)
        p["kvi_elasticity_multiplier"] = mult
        res = _run_policy(gathered, p, as_of)
        counts = Counter(c["chosen"].name for c in res["candidates"])
        rows.append({
            "kvi_elasticity_multiplier": f"{mult:.1f}",
            "HOLD": counts.get("HOLD", 0),
            "MATCH": counts.get("MATCH", 0),
            "BEAT": counts.get("BEAT", 0),
        })
    return rows


def _oil_006_diagnostic(gathered: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
    prod = next((p for p in gathered["products"] if p["sku"] == "OIL-006"), None)
    if prod is None:
        return {"present": False}
    comp_entries = []
    for (sku, cid), obs in sorted(gathered["competitor_series"].items()):
        if sku != "OIL-006" or not obs:
            continue
        latest = sorted(obs, key=lambda r: r["price_date"])[-1]
        gap = _exact_gap_pct(prod["our_price"], prod["pack_size"], latest["price"], latest["pack_size"])
        comp_entries.append({
            "competitor_id": cid,
            "comp_price": str(latest["price"]),
            "comp_pack": str(latest["pack_size"]),
            "gap_pct_exact_raw": str(gap),
            "below_threshold": gap < Decimal(str(policy["gap_threshold_pct"])),
        })
    return {
        "present": True,
        "sku": "OIL-006",
        "our_price": str(prod["our_price"]),
        "our_pack": str(prod["pack_size"]),
        "threshold_pct": str(policy["gap_threshold_pct"]),
        "competitors": comp_entries,
        "recommendation": "KEEP_BELOW_THRESHOLD_PENDING_SPONSOR_REVIEW",
    }


def _inv_s5_transfer_economics() -> dict[str, Any]:
    """Deterministic INV-S5 transfer economics diagnostics (SYNTHETIC, transport-only bounds)."""
    low = econ.evaluate_transfer_economics(
        sku="OIL-001",
        recipient_shortage=35,
        case_pack_units=10,
        donor_spare=40,
        expected_recovered_units=35,
        unit_transfer_cost=Decimal("0.12"),
    )
    high = econ.evaluate_transfer_economics(
        sku="OIL-001",
        recipient_shortage=35,
        case_pack_units=10,
        donor_spare=40,
        expected_recovered_units=35,
        unit_transfer_cost=Decimal("0.32"),
    )
    return {
        "evidence_classification": "SYNTHETIC",
        "scenario_id": "INV-S5",
        "recipient_shortage_units": 35,
        "case_pack_units": 10,
        "minimum_case_pack_transfer_units": low.minimum_case_pack_transfer,
        "donor_spare_feasible_units": 40,
        "donor_spare_infeasible_units": 30,
        "low_freight_rate_gbp_per_unit": "0.12",
        "low_freight_total_gbp": str(low.transfer_cost_total),
        "low_transport_only_be_unit_contrib_gbp": str(low.transport_only_break_even_unit_contribution),
        "high_freight_rate_gbp_per_unit": "0.32",
        "high_freight_total_gbp": str(high.transfer_cost_total),
        "high_transport_only_be_unit_contrib_gbp": str(high.transport_only_break_even_unit_contribution),
        "classification": low.classification.value,
        "missing_cost_inputs": low.missing_cost_inputs,
        "note": "Transport-only break-even is NOT full profitability; handling, donor loss, and holding cost are missing.",
    }


def build_validation_report(
    gathered: dict[str, Any],
    policy: dict[str, Any],
    policy_version: str,
    policy_sha256: str,
    as_of: date,
) -> dict[str, Any]:
    assumptions = _load_assumptions()
    base_result = _run_policy(gathered, policy, as_of)
    counts = Counter(c["chosen"].name for c in base_result["candidates"])
    cand_rows = _build_candidate_rows(gathered, base_result, policy)
    oil_002 = next((r for r in cand_rows if r["sku"] == "OIL-002"), None)
    return {
        "report_type": "UC4_PHASE_2A_BV_COMMERCIAL_VALIDATION",
        "analysis_only": True,
        "as_of_date": as_of.isoformat(),
        "interim_review_owner": "Promothesh Chatterjee",
        "versions": {
            "policy_version": policy_version,
            "policy_sha256": policy_sha256,
            "competitive_engine_version": comp_eng.MODEL_VERSION,
            "assumptions_version": assumptions["version"],
            "assumptions_count": len(assumptions["assumptions"]),
            "cycle_data_fingerprint": gathered.get("cycle_data_fingerprint", ""),
        },
        "baseline": {
            "total_recommendations": len(cand_rows),
            "HOLD": counts.get("HOLD", 0),
            "MATCH": counts.get("MATCH", 0),
            "BEAT": counts.get("BEAT", 0),
            "blocked_count": len(base_result.get("blocked", [])),
            "quarantined_count": len(base_result.get("quarantined", [])),
        },
        "candidates": cand_rows,
        "halo_switch_sweep": _halo_switch_sweep(gathered, policy, as_of),
        "elasticity_sweep": _elasticity_sweep(gathered, policy, as_of),
        "joint_halo_erosion_sweep": _joint_halo_erosion_sweep(gathered, policy, as_of),
        "oil_006_diagnostic": _oil_006_diagnostic(gathered, policy),
        "oil_002_display_reconciliation": {
            "present": oil_002 is not None,
            "gap_pct_v1_display": oil_002["gap_pct_v1_display"] if oil_002 else None,
            "gap_pct_exact_raw": oil_002["gap_pct_exact_raw"] if oil_002 else None,
            "recommendation": "KEEP_V1_COMPATIBILITY_NOW_ADOPT_RAW_RATIO_ROUNDING_IN_V2",
        },
        "inv_s5_transfer_economics": _inv_s5_transfer_economics(),
        "labels_disclaimer": (
            "All figures are ESTIMATE, SYNTHETIC, INFERRED, ASSUMPTION, or DIAGNOSTIC. "
            "No live retailer data or production approval is implied."
        ),
    }


def render_markdown(report: dict[str, Any]) -> str:
    b = report["baseline"]
    v = report["versions"]
    hs = report["halo_switch_sweep"]
    inv = report["inv_s5_transfer_economics"]
    lines = [
        "# UC4 Phase 2A-BV — Commercial Policy Validation Report (Analysis-Only)",
        "",
        f"- **As-of date:** `{report['as_of_date']}`",
        f"- **Interim review owner:** `{report['interim_review_owner']}`",
        f"- **Policy version:** `{v['policy_version']}` (`{v['policy_sha256'][:12]}...`)",
        f"- **Competitive engine:** `{v['competitive_engine_version']}`",
        f"- **Assumptions register:** `{v['assumptions_version']}` ({v['assumptions_count']} items)",
        f"- **Baseline outcome (`ESTIMATE`):** `{b['HOLD']} HOLD / {b['MATCH']} MATCH / {b['BEAT']} BEAT` "
        f"(total `{b['total_recommendations']}`, blocked `{b['blocked_count']}`, quarantined `{b['quarantined_count']}`)",
        "",
        "> " + report["labels_disclaimer"],
        "",
        "## Qualifying Candidates & Option Economics (`ESTIMATE`)",
        "",
        "| SKU | Comp | Our | Rival | v1 Gap % | Exact Gap % | Persist | Chosen | Halo Dep | MATCH BE Halo (£/u) | MATCH Class |",
        "|---|---|---:|---:|---:|---:|---:|---|---:|---:|---|",
    ]
    for r in report["candidates"]:
        match_opt = next((o for o in r["options"] if o["option_name"] == "MATCH"), None)
        be = match_opt["break_even_halo_per_unit"] if match_opt and match_opt["break_even_halo_per_unit"] else "—"
        mcls = match_opt["classification"] if match_opt else "—"
        lines.append(
            f"| `{r['sku']}` | `{r['competitor_id']}` | £{r['our_price']} | £{r['comp_price']} "
            f"| {r['gap_pct_v1_display']}% | {r['gap_pct_exact_raw']}% | {r['persist_days']}d "
            f"| **{r['chosen']}** | {r['depends_on_halo']} | {be} | `{mcls}` |"
        )
    lines.extend([
        "",
        "## Operational Policy-Switch Halo Threshold (`£0.00`–`£0.60`, step `£0.01`)",
        "",
        "| SKU | First MATCH halo (£/extra unit) |",
        "|---|---:|",
    ])
    for sku, val in hs["operational_switch_to_match_gbp"].items():
        lines.append(f"| `{sku}` | £{val} |")
    lines.extend([
        "",
        "## Joint Halo × HOLD Weekly Erosion Sweep (`ESTIMATE`)",
        "",
        "| Halo (£/u) | Erosion (%/wk) | HOLD | MATCH | BEAT | MATCH SKUs | BEAT SKUs |",
        "|---:|---:|---:|---:|---:|---|---|",
    ])
    for row in report["joint_halo_erosion_sweep"]:
        lines.append(
            f"| {row['halo_gbp']} | {row['hold_weekly_erosion_pct']} | {row['HOLD']} | {row['MATCH']} "
            f"| {row['BEAT']} | {', '.join(row['match_skus']) or '—'} | {', '.join(row['beat_skus']) or '—'} |"
        )
    lines.extend([
        "",
        "## Special Diagnostics",
        "",
        f"- **`OIL-006` (`ASSUMPTION`):** threshold `{report['oil_006_diagnostic'].get('threshold_pct')}%`; "
        f"decision `{report['oil_006_diagnostic'].get('recommendation')}`.",
        f"- **`OIL-002` display reconciliation:** v1 `{report['oil_002_display_reconciliation']['gap_pct_v1_display']}%` "
        f"vs exact raw `{report['oil_002_display_reconciliation']['gap_pct_exact_raw']}%` "
        f"(`{report['oil_002_display_reconciliation']['recommendation']}`).",
        f"- **`INV-S5` transfer economics (`SYNTHETIC`):** transfer `{inv['minimum_case_pack_transfer_units']}` units "
        f"for `{inv['recipient_shortage_units']}` recovered sales; freight `£{inv['low_freight_total_gbp']}`–"
        f"`£{inv['high_freight_total_gbp']}`; transport-only break-even "
        f"`£{inv['low_transport_only_be_unit_contrib_gbp']}`–`£{inv['high_transport_only_be_unit_contrib_gbp']}`/unit "
        f"(`{inv['classification']}`).",
        "",
    ])
    return "\n".join(lines)


def generate_validation_report(
    db_url: str | None = None,
    as_of: date | None = None,
) -> tuple[dict[str, Any], str]:
    snap = load_policy_snapshot("competitive")
    policy = snap.as_mutable_dict()
    with get_engine(db_url).connect() as conn:
        if as_of is None:
            as_of = data.latest_date(conn)
            if as_of is None:
                raise SystemExit("No data loaded. Run: python -m mockworld.load")
        gathered = data.gather(conn, as_of, policy["lookback_days"], policy["sales_window_days"])
    report = build_validation_report(gathered, policy, snap.version, snap.sha256, as_of)
    return report, render_markdown(report)


def main() -> None:
    ap = argparse.ArgumentParser(description="Write read-only Phase 2A-BV commercial validation report.")
    ap.add_argument("--as-of", type=date.fromisoformat, help="simulated date (default: latest data)")
    ap.add_argument("--out-md", type=Path, help="output Markdown path")
    ap.add_argument("--out-json", type=Path, help="output JSON path")
    args = ap.parse_args()

    report, md = generate_validation_report(get_settings().database_url, args.as_of)
    if args.out_md is not None:
        args.out_md.parent.mkdir(parents=True, exist_ok=True)
        args.out_md.write_text(md, encoding="utf-8")
        print(f"wrote {args.out_md}")
    if args.out_json is not None:
        args.out_json.parent.mkdir(parents=True, exist_ok=True)
        args.out_json.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(f"wrote {args.out_json}")
    b = report["baseline"]
    print(f"as_of={report['as_of_date']} baseline={b['HOLD']} HOLD / {b['MATCH']} MATCH / {b['BEAT']} BEAT")


if __name__ == "__main__":
    main()
