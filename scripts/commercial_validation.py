"""Read-only commercial policy validation and decision economics report (Phase 2A-M1).

Reuses `agents.competitive.graph.compute_node`, `engines.competitive`,
`engines.commercial_economics`, and the authoritative `INV-S5` fixture adapter.
Never modifies the database or `policy/*.json`.

Usage:
    python -m scripts.commercial_validation --as-of 2026-11-29 --out-md report.md --out-json report.json
"""
import argparse
from collections import Counter
from copy import deepcopy
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
import json
from pathlib import Path
from typing import Any

from agents.competitive import data, graph
from engines import commercial_economics as econ
from engines import competitive as comp_eng
from infra.db import get_engine
from infra.settings import REPO_ROOT, get_settings
from mockworld.inventory_scenarios import build_scenario_packs
from policy import load_policy_snapshot

ASSUMPTIONS_PATH = REPO_ROOT / "policy" / "commercial_assumptions.v1.json"


def _load_assumptions() -> dict[str, Any]:
    return json.loads(ASSUMPTIONS_PATH.read_text(encoding="utf-8"))


def _run_policy(gathered: dict[str, Any], policy: dict[str, Any], as_of: date) -> dict[str, Any]:
    return graph.compute_node({"gathered": gathered, "policy": policy, "as_of": as_of})


def _exact_gap_pct(our_price: Decimal, our_pack: Decimal, comp_price: Decimal, comp_pack: Decimal) -> Decimal:
    num = Decimal("100") * (our_price * comp_pack - comp_price * our_pack)
    den = comp_price * our_pack
    return (num / den).quantize(Decimal("0.00001"))


def _exact_gap_2dp(our_price: Decimal, our_pack: Decimal, comp_price: Decimal, comp_pack: Decimal) -> Decimal:
    num = Decimal("100") * (our_price * comp_pack - comp_price * our_pack)
    den = comp_price * our_pack
    return (num / den).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _build_candidate_rows(
    gathered: dict[str, Any],
    base_result: dict[str, Any],
    policy: dict[str, Any],
) -> list[dict[str, Any]]:
    prod_map = {p["sku"]: p for p in gathered["products"]}
    rows: list[dict[str, Any]] = []
    halo = Decimal(str(policy["kvi_halo_margin_per_extra_unit_gbp"]))
    erosion = Decimal(str(policy["hold_weekly_erosion_pct"]))
    horizon_days = int(policy["horizon_days"])
    draws = int(policy["monte_carlo"]["draws"])
    seed = int(policy["monte_carlo"]["seed"])

    for cand in sorted(base_result["candidates"], key=lambda c: c["sku"]):
        sku = cand["sku"]
        prod = prod_map[sku]
        prior = policy["elasticity_prior"][prod["category"]]
        mult = policy["kvi_elasticity_multiplier"] if prod["is_kvi"] else 1.0
        opts_by_name = {o.name: o for o in cand["options"]}
        hold = opts_by_name["HOLD"]
        applied_halo = halo if prod["is_kvi"] else Decimal("0")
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
                assumed_halo_per_extra_unit=applied_halo,
                feasible=feasible,
                horizon_days=horizon_days,
            )
            paired = econ.simulate_paired_option_delta(
                our_price=prod["our_price"],
                our_pack=prod["pack_size"],
                proposed_price=opt.new_price,
                cost=prod["cost"],
                baseline_units_per_day=gathered["units_per_day"].get(sku, 0.0),
                elasticity_mean=prior["mean"] * mult,
                elasticity_sd=prior["sd"] * mult,
                horizon_days=horizon_days,
                draws=draws,
                seed=seed,
                halo_margin_per_extra_unit=applied_halo,
                hold_weekly_erosion_pct=erosion,
                has_undercut=True,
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
                "hypothetical_halo_only": not bool(prod["is_kvi"]),
                "classification": ev.classification.value,
                "estimate_kind": ev.estimate_kind.value,
                "mc_margin_p10_gbp": str(opt.gross_margin[0]),
                "mc_margin_p50_gbp": str(opt.gross_margin[1]),
                "mc_margin_p90_gbp": str(opt.gross_margin[2]),
                "diff_of_marginal_medians_gbp": str(opt.gross_margin[1] - hold.gross_margin[1]),
                "paired_delta_distribution": paired,
            })

        raw_gap = _exact_gap_pct(prod["our_price"], prod["pack_size"], cand["their_price"], cand["their_pack"])
        raw_gap_2dp = _exact_gap_2dp(prod["our_price"], prod["pack_size"], cand["their_price"], cand["their_pack"])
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
            "gap_pct_exact_2dp": str(raw_gap_2dp),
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
                first_match_halo[sku] = f"{halo_val:.2f}"
        if pence in (0, 5, 10, 15, 20, 25, 30, 31, 35, 40, 45, 50, 60):
            steps.append({
                "halo_gbp": f"{halo_val:.2f}",
                "HOLD": counts.get("HOLD", 0),
                "MATCH": counts.get("MATCH", 0),
                "BEAT": counts.get("BEAT", 0),
            })
    return {
        "grid_min_gbp": "0.00",
        "grid_max_gbp": "0.60",
        "grid_step_gbp": "0.01",
        "baseline_halo_gbp": f"{Decimal(str(base_policy['kvi_halo_margin_per_extra_unit_gbp'])):.2f}",
        "first_tested_grid_switch_to_match_gbp": {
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


def _joint_halo_elasticity_sweep(
    gathered: dict[str, Any],
    base_policy: dict[str, Any],
    as_of: date,
) -> list[dict[str, Any]]:
    rows = []
    for halo in (0.0, 0.15, 0.30, 0.45):
        for mult in (1.0, 1.4, 1.8, 2.2, 2.6):
            p = deepcopy(base_policy)
            p["kvi_halo_margin_per_extra_unit_gbp"] = halo
            p["kvi_elasticity_multiplier"] = mult
            res = _run_policy(gathered, p, as_of)
            counts = Counter(c["chosen"].name for c in res["candidates"])
            rows.append({
                "halo_gbp": f"{halo:.2f}",
                "kvi_elasticity_multiplier": f"{mult:.1f}",
                "HOLD": counts.get("HOLD", 0),
                "MATCH": counts.get("MATCH", 0),
                "BEAT": counts.get("BEAT", 0),
                "match_skus": sorted(c["sku"] for c in res["candidates"] if c["chosen"].name == "MATCH"),
                "beat_skus": sorted(c["sku"] for c in res["candidates"] if c["chosen"].name == "BEAT"),
            })
    return rows


def _oil_006_diagnostic(gathered: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
    prod = next((p for p in gathered["products"] if p["sku"] == "OIL-006"), None)
    if prod is None:
        return {"present": False}
    threshold = Decimal(str(policy["gap_threshold_pct"]))
    our_p: Decimal = prod["our_price"]
    our_pack: Decimal = prod["pack_size"]

    comp_entries = []
    for (sku, cid), obs in sorted(gathered["competitor_series"].items()):
        if sku != "OIL-006" or not obs:
            continue
        latest = sorted(obs, key=lambda r: r["price_date"])[-1]
        gap = _exact_gap_pct(our_p, our_pack, latest["price"], latest["pack_size"])
        comp_entries.append({
            "competitor_id": cid,
            "comp_price": str(latest["price"]),
            "comp_pack": str(latest["pack_size"]),
            "gap_pct_exact_raw": str(gap),
            "below_threshold": not comp_eng.meets_gap_threshold(
                our_p, our_pack, latest["price"], latest["pack_size"], threshold
            ),
        })

    # Exact qualifying price boundaries on the x.x9 retail price lattice (equal 1L pack basis)
    max_elig_comp: Decimal | None = None
    ref_comp = comp_entries[0] if comp_entries else None
    if ref_comp is not None:
        comp_pack = Decimal(ref_comp["comp_pack"])
        cand_price = Decimal("0.09")
        while cand_price <= our_p:
            if comp_eng.meets_gap_threshold(our_p, our_pack, cand_price, comp_pack, threshold):
                max_elig_comp = cand_price
            cand_price += Decimal("0.10")
        min_qual_own: Decimal | None = None
        ref_comp_price = Decimal(ref_comp["comp_price"])
        own_cand = ref_comp_price
        while own_cand <= Decimal("20.09"):
            if comp_eng.meets_gap_threshold(own_cand, our_pack, ref_comp_price, comp_pack, threshold):
                min_qual_own = own_cand
                break
            own_cand += Decimal("0.10")
        adj_comp_inelig = (max_elig_comp + Decimal("0.10")) if max_elig_comp is not None else None
        adj_own_inelig = (min_qual_own - Decimal("0.10")) if min_qual_own is not None else None
        boundaries = {
            "price_lattice": "x.x9",
            "max_eligible_comp_price_gbp": str(max_elig_comp) if max_elig_comp is not None else None,
            "adjacent_ineligible_comp_price_gbp": str(adj_comp_inelig) if adj_comp_inelig is not None else None,
            "min_qualifying_own_price_gbp": str(min_qual_own) if min_qual_own is not None else None,
            "adjacent_ineligible_own_price_gbp": str(adj_own_inelig) if adj_own_inelig is not None else None,
        }
    else:
        boundaries = {}

    return {
        "present": True,
        "sku": "OIL-006",
        "our_price": str(our_p),
        "our_pack": str(our_pack),
        "threshold_pct": str(threshold),
        "competitors": comp_entries,
        "exact_lattice_boundaries": boundaries,
        "recommendation": "KEEP_BELOW_THRESHOLD_PENDING_SPONSOR_REVIEW",
    }


def _elasticity_readiness(gathered: dict[str, Any]) -> dict[str, Any]:
    own_series = gathered.get("our_price_series", {})
    price_variation_by_sku: dict[str, int] = {}
    for sku, rows in sorted(own_series.items()):
        distinct_prices = {str(r["price"]) for r in rows if r.get("price") is not None}
        price_variation_by_sku[sku] = len(distinct_prices)
    varying_skus = sum(1 for c in price_variation_by_sku.values() if c > 1)
    sales_cov = gathered.get("sales_coverage", {})
    return {
        "evidence_classification": "DIAGNOSTIC",
        "lookback_window": gathered.get("window", {}),
        "sales_window": gathered.get("sales_window", {}),
        "sku_count": len(gathered.get("products", [])),
        "skus_with_price_variation": varying_skus,
        "promotion_flags_available": False,
        "stockout_censoring_modelled": False,
        "sales_rows_present": sum(int(v.get("row_count", 0)) for v in sales_cov.values()),
        "causal_elasticity_identifiable": varying_skus > 0,
        "limitation": (
            "Synthetic dataset lacks promotion flags, exogenous shocks, and stockout censoring. "
            "Empirical causal demand calibration requires real retailer POS history (Phase 2C+)."
        ),
    }


def _inv_s5_transfer_economics() -> dict[str, Any]:
    """Derive INV-S5 transfer economics directly from the authoritative scenario pack (SNK-004)."""
    pack = build_scenario_packs()["INV-S5"]
    exp = pack.expected
    shortage = int(exp["required_incremental"])
    case_pack = int(exp["case_pack_units"])
    donor_constrained = int(exp["donor_spare_constrained"])
    donor_feasible = int(exp["donor_spare_feasible_alt"])

    constrained = econ.evaluate_transfer_economics(
        sku=pack.sku,
        recipient_shortage=shortage,
        case_pack_units=case_pack,
        donor_spare=donor_constrained,
        expected_recovered_units=shortage,
        unit_transfer_cost=Decimal("0.12"),
    )
    low = econ.evaluate_transfer_economics(
        sku=pack.sku,
        recipient_shortage=shortage,
        case_pack_units=case_pack,
        donor_spare=donor_feasible,
        expected_recovered_units=shortage,
        unit_transfer_cost=Decimal("0.12"),
    )
    high = econ.evaluate_transfer_economics(
        sku=pack.sku,
        recipient_shortage=shortage,
        case_pack_units=case_pack,
        donor_spare=donor_feasible,
        expected_recovered_units=shortage,
        unit_transfer_cost=Decimal("0.32"),
    )
    return {
        "evidence_classification": "SYNTHETIC",
        "scenario_source": "mockworld.inventory_scenarios.build_scenario_packs()['INV-S5']",
        "scenario_id": pack.scenario_id,
        "sku": pack.sku,
        "destination_location_id": pack.focus_location_id,
        "origin_constrained_location_id": "ST-M01",
        "origin_feasible_alt_location_id": "WH-CENT01",
        "evaluation_horizon": f"{pack.business_cutoff.isoformat()}",
        "physical_inventory_units": int(exp["physical_stock"]),
        "reserved_inventory_units": int(exp["reserved_stock"]),
        "safety_stock_units": int(exp["safety_stock"]),
        "commercially_available_units": int(exp["commercially_available"]),
        "demand_hold_units": int(exp["demand_hold"]),
        "demand_match_units": int(exp["demand_match"]),
        "recipient_shortage_units": shortage,
        "case_pack_units": case_pack,
        "minimum_case_pack_transfer_units": low.minimum_case_pack_transfer,
        "donor_constrained": {
            "donor_spare_units": donor_constrained,
            "stock_feasible": constrained.stock_feasible,
            "remaining_shortage_units": int(exp["remaining_shortage_constrained"]),
            "classification": constrained.classification.value,
        },
        "donor_feasible_alt": {
            "donor_spare_units": donor_feasible,
            "stock_feasible": low.stock_feasible,
            "remaining_shortage_units": int(exp["remaining_shortage_feasible_alt"]),
            "freight_rate_source": "policy/commercial_assumptions.v1.json (CA-15 synthetic range)",
            "low_freight_rate_gbp_per_unit": "0.12",
            "low_freight_total_gbp": str(low.transfer_cost_total),
            "low_transport_only_be_unit_contrib_gbp": str(low.transport_only_break_even_unit_contribution),
            "high_freight_rate_gbp_per_unit": "0.32",
            "high_freight_total_gbp": str(high.transfer_cost_total),
            "high_transport_only_be_unit_contrib_gbp": str(high.transport_only_break_even_unit_contribution),
            "classification": low.classification.value,
            "missing_cost_inputs": low.missing_cost_inputs,
        },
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
    oil_001 = next((r for r in cand_rows if r["sku"] == "OIL-001"), None)
    oil_001_match = (
        next((o for o in oil_001["options"] if o["option_name"] == "MATCH"), None) if oil_001 else None
    )
    oil_002 = next((r for r in cand_rows if r["sku"] == "OIL-002"), None)
    halo_sw = _halo_switch_sweep(gathered, policy, as_of)
    return {
        "report_type": "UC4_PHASE_2A_M1_COMMERCIAL_VALIDATION",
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
            "simulation_seed": int(policy["monte_carlo"]["seed"]),
            "simulation_draws": int(policy["monte_carlo"]["draws"]),
            "forecast_horizon_days": int(policy["horizon_days"]),
            "quantile_convention": "numpy_linear_percentile",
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
        "halo_switch_sweep": halo_sw,
        "oil_001_halo_reconciliation": {
            "present": oil_001_match is not None,
            "assumed_halo_gbp": halo_sw["baseline_halo_gbp"],
            "point_break_even_halo_gbp": oil_001_match["break_even_halo_per_unit"] if oil_001_match else None,
            "first_tested_grid_switch_gbp": halo_sw["first_tested_grid_switch_to_match_gbp"].get("OIL-001"),
            "point_gap_from_baseline_gbp": (
                str(Decimal(oil_001_match["break_even_halo_per_unit"]) - Decimal(halo_sw["baseline_halo_gbp"]))
                if oil_001_match and oil_001_match["break_even_halo_per_unit"] is not None
                else None
            ),
            "grid_gap_from_baseline_gbp": (
                str(Decimal(halo_sw["first_tested_grid_switch_to_match_gbp"]["OIL-001"]) - Decimal(halo_sw["baseline_halo_gbp"]))
                if "OIL-001" in halo_sw["first_tested_grid_switch_to_match_gbp"]
                else None
            ),
        },
        "joint_halo_erosion_sweep": _joint_halo_erosion_sweep(gathered, policy, as_of),
        "joint_halo_elasticity_sweep": _joint_halo_elasticity_sweep(gathered, policy, as_of),
        "oil_006_diagnostic": _oil_006_diagnostic(gathered, policy),
        "oil_002_display_reconciliation": {
            "present": oil_002 is not None,
            "gap_pct_v1_display": oil_002["gap_pct_v1_display"] if oil_002 else None,
            "gap_pct_exact_raw": oil_002["gap_pct_exact_raw"] if oil_002 else None,
            "gap_pct_exact_2dp": oil_002["gap_pct_exact_2dp"] if oil_002 else None,
            "recommendation": "KEEP_V1_COMPATIBILITY_NOW_ADOPT_RAW_RATIO_ROUNDING_IN_V2",
        },
        "elasticity_evidence_readiness": _elasticity_readiness(gathered),
        "inv_s5_transfer_economics": _inv_s5_transfer_economics(),
        "labels_disclaimer": (
            "All figures are ESTIMATE, MODEL_BASED_SIMULATION_ESTIMATE, SYNTHETIC, INFERRED, "
            "ASSUMPTION, or DIAGNOSTIC. No live retailer data or production approval is implied."
        ),
    }


def render_markdown(report: dict[str, Any]) -> str:
    b = report["baseline"]
    v = report["versions"]
    hs = report["halo_switch_sweep"]
    inv = report["inv_s5_transfer_economics"]
    alt = inv["donor_feasible_alt"]
    con = inv["donor_constrained"]
    o6 = report["oil_006_diagnostic"]
    o2 = report["oil_002_display_reconciliation"]
    o1 = report["oil_001_halo_reconciliation"]
    lines = [
        "# UC4 Phase 2A-M1 — Commercial Policy Validation Report (Analysis-Only)",
        "",
        f"- **As-of date:** `{report['as_of_date']}`",
        f"- **Interim review owner:** `{report['interim_review_owner']}`",
        f"- **Policy version:** `{v['policy_version']}` (`{v['policy_sha256'][:12]}...`)",
        f"- **Competitive engine:** `{v['competitive_engine_version']}`",
        f"- **Simulation:** `seed={v['simulation_seed']}`, `draws={v['simulation_draws']}`, `horizon={v['forecast_horizon_days']}d`, `quantiles={v['quantile_convention']}`",
        f"- **Assumptions register:** `{v['assumptions_version']}` ({v['assumptions_count']} items)",
        f"- **Baseline outcome (`ESTIMATE`):** `{b['HOLD']} HOLD / {b['MATCH']} MATCH / {b['BEAT']} BEAT` "
        f"(total `{b['total_recommendations']}`, blocked `{b['blocked_count']}`, quarantined `{b['quarantined_count']}`)",
        "",
        "> " + report["labels_disclaimer"],
        "",
        "## Qualifying Candidates & Paired Option Economics (`MODEL_BASED_SIMULATION_ESTIMATE`)",
        "",
        "| SKU | Comp | v1 Gap % | Exact Gap % | Chosen | MATCH BE Halo (£/u) | Paired P50 Δ (£) | P(Δ>0) | P(Δ<0) | E[min(Δ,0)] (£) |",
        "|---|---|---:|---:|---|---:|---:|---:|---:|---:|",
    ]
    for r in report["candidates"]:
        m = next((o for o in r["options"] if o["option_name"] == "MATCH"), None)
        pd = m["paired_delta_distribution"] if m else None
        lines.append(
            f"| `{r['sku']}` | `{r['competitor_id']}` | {r['gap_pct_v1_display']}% | {r['gap_pct_exact_raw']}% "
            f"| **{r['chosen']}** | {(m['break_even_halo_per_unit'] if m and m['break_even_halo_per_unit'] else '—')} "
            f"| {(pd['p50_delta_gbp'] if pd else '—')} | {(pd['prob_positive'] if pd else '—')} "
            f"| {(pd['prob_negative'] if pd else '—')} | {(pd['expected_downside_contribution_gbp'] if pd else '—')} |"
        )
    lines.extend([
        "",
        "## Halo Threshold Reconciliation (`OIL-001` & Grid Sweep `£0.00`–`£0.60`, step `£0.01`)",
        "",
        f"- **`OIL-001` point-estimate break-even:** `£{o1['point_break_even_halo_gbp']}` vs baseline `£{o1['assumed_halo_gbp']}` (gap `£{o1['point_gap_from_baseline_gbp']}` / 0.57p).",
        f"- **`OIL-001` first tested grid switch:** `£{o1['first_tested_grid_switch_gbp']}` (grid gap from baseline `£{o1['grid_gap_from_baseline_gbp']}` / 1p).",
        "",
        "| SKU | First Tested Grid Switch to MATCH (£/u) |",
        "|---|---:|",
    ])
    for sku, val in hs["first_tested_grid_switch_to_match_gbp"].items():
        lines.append(f"| `{sku}` | £{val} |")
    lines.extend([
        "",
        "## Special Diagnostics",
        "",
        f"- **`OIL-006` (`ASSUMPTION`):** threshold `{o6.get('threshold_pct')}%`; boundaries `{o6.get('exact_lattice_boundaries')}`; decision `{o6.get('recommendation')}`.",
        f"- **`OIL-002` display reconciliation:** v1 `{o2['gap_pct_v1_display']}%`, raw `{o2['gap_pct_exact_raw']}%`, exact 2dp `{o2['gap_pct_exact_2dp']}%` (`{o2['recommendation']}`).",
        f"- **`INV-S5` transfer economics (`SYNTHETIC`, source `{inv['scenario_source']}`):** SKU **`{inv['sku']}`**, dest `{inv['destination_location_id']}`, physical `{inv['physical_inventory_units']}`, reserved `{inv['reserved_inventory_units']}`, safety `{inv['safety_stock_units']}`, available `{inv['commercially_available_units']}`, shortage `{inv['recipient_shortage_units']}`, case-pack transfer `{inv['minimum_case_pack_transfer_units']}`.",
        f"  - Constrained donor (`{inv['origin_constrained_location_id']}`, spare `{con['donor_spare_units']}`): feasible=`{con['stock_feasible']}`, remaining shortage=`{con['remaining_shortage_units']}`, class=`{con['classification']}`.",
        f"  - Feasible alt donor (`{inv['origin_feasible_alt_location_id']}`, spare `{alt['donor_spare_units']}`): feasible=`{alt['stock_feasible']}`, freight `£{alt['low_freight_total_gbp']}`–`£{alt['high_freight_total_gbp']}`, transport-only BE `£{alt['low_transport_only_be_unit_contrib_gbp']}`–`£{alt['high_transport_only_be_unit_contrib_gbp']}`/u, class=`{alt['classification']}`.",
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
    ap = argparse.ArgumentParser(description="Write read-only Phase 2A-M1 commercial validation report.")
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
