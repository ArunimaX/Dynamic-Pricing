"""Single Authoritative Shared Acceptance Evaluator CLI (UC4 Phase 5.1-R3C-R3).

Hardened across R3-D01..R3-D06 so BOTH the clean connected acceptance runner AND every
integrated negative/mutation control execute this EXACT validation path:
- R3-D01: Five-way financial consistency (raw Layer A -> independent Layer B ->
  persisted Layer C -> frozen contract D -> browser DOM readback E).
- R3-D02: Complete agent participation & upstream lineage across ALL logical cases
  (A, B1, B2_BASE, B2_RESV, C, D, E_FUNDED, E_UNFUNDED, F, G01-G09, H) including
  exact Inventory/Commodity/Competitive/Forecast references and world/SKU/scenario match.
- R3-D03: Mandatory approval, decision, reservation, event, delivery, receipt, and
  historical revision state reconciliation for Cases D and H.
- R3-D04: Mandatory complete browser verification for {A, B1, C, D_PROMO, D_COMM, F, H_V1, H_V2}
  with actual DOM financial readback. Missing/null browser_verification FAILS full acceptance!
  Diagnostic `--backend-only-diagnostic` mode explicitly cannot emit full acceptance PASS.
- R3-D05: Production abstention isolation checks for G01-G09 with matched positive controls.
- R3-D06: Independent Competitive 9p price-point derivation from raw competitor prices &
  explicit typed demand provenance across A, B1, B2_BASE, B2_RESV, C, and F.

CLI:
  python -m scripts.r3cr2_evaluator --bundle <bundle.json> --contract <contract.json> [--output <out.json>] [--backend-only-diagnostic]
"""
from __future__ import annotations

import argparse
from decimal import Decimal
import json
from pathlib import Path
from typing import Any

from scripts.r3cr1_oracle import (
    compute_commercial_expected,
    compute_commodity_expected,
    compute_promo_expected,
    indep_price_point_at_or_below,
    q2,
    q4,
)
from scripts.r3cr2_contract import ContractValidationError, MANDATORY_FINANCIAL_FIELDS, load_and_validate_contract_v3

REQUIRED_BROWSER_CASES = ("A", "B1", "C", "D_PROMO", "D_COMM", "F", "H_V1", "H_V2")
REQUIRED_LOGICAL_PROV_CASES = {
    "A": ("competitive", "inventory", "commercial"),
    "B1": ("competitive", "inventory", "commercial"),
    "B2_BASE": ("competitive", "inventory", "commercial"),
    "B2_RESV": ("competitive", "inventory", "commercial"),
    "C": ("competitive", "commodity", "commercial"),
    "D": ("competitive", "promotion", "commercial"),
    "E_FUNDED": ("promotion",),
    "E_UNFUNDED": ("promotion",),
    "F": ("competitive", "inventory", "commodity", "promotion", "commercial"),
    "H": ("promotion", "commercial"),
}
REQUIRED_DEMAND_PROV_CASES = ("A", "B1", "B2_BASE", "B2_RESV", "C", "F")


def _extract_observed_financial_map(bundle: dict[str, Any]) -> dict[str, dict[str, tuple[Any, str]]]:
    """Map EVERY mandatory contract financial field -> (observed_value, source_table_and_pk)."""
    cases = bundle["cases"]
    a_c = cases["A"]["layer_c_observed"]
    a_id = a_c["recommendation_id"]
    b1_c = cases["B1"]["layer_c_observed"]
    b1_id = b1_c["recommendation_id"]
    b2b_c = cases["B2_BASE"]["layer_c_observed"]
    b2r_c = cases["B2_RESV"]["layer_c_observed"]
    c_c = cases["C"]["layer_c_observed"]
    c_id = c_c["recommendation_id"]
    d_p = cases["D"]["layer_c_observed"]["promotion"]
    d_pid = d_p["recommendation_id"]
    ef_c = cases["E"]["funded"]["layer_c"]
    eu_c = cases["E"]["unfunded"]["layer_c"]
    f_c = cases["F"]["layer_c_observed"]
    f_id = f_c["recommendation_id"]
    h_v1 = cases["H"]["historical_v1"]
    h_v2 = cases["H"]["revised_v2"]

    d_base_derived = None
    if "layer_a_raw" in cases["D"]:
        d_raw = cases["D"]["layer_a_raw"]
        d_base_derived = compute_promo_expected(d_raw)["baseline_contribution"]
    elif "layer_b_expected" in cases["D"]:
        d_base_derived = cases["D"]["layer_b_expected"].get("baseline_contribution")

    return {
        "A": {
            "competitive_match_price": (a_c["alternatives"]["MATCH_COMPETITOR"]["price"], f"commercial.recommendation:{a_id}"),
            "hold_fulfilled": (a_c["alternatives"]["HOLD_CURRENT_PRICE"]["fulfilled"], f"commercial.recommendation:{a_id}"),
            "hold_contrib": (a_c["alternatives"]["HOLD_CURRENT_PRICE"]["contrib"], f"commercial.recommendation:{a_id}"),
            "match_fulfilled": (a_c["alternatives"]["MATCH_COMPETITOR"]["fulfilled"], f"commercial.recommendation:{a_id}"),
            "match_contrib": (a_c["alternatives"]["MATCH_COMPETITOR"]["contrib"], f"commercial.recommendation:{a_id}"),
            "match_net_low": (a_c["alternatives"]["MATCH_COMPETITOR"]["net_low"], f"commercial.recommendation:{a_id}"),
        },
        "B": {
            "b1_hold_fulfilled": (b1_c["alternatives"]["HOLD_CURRENT_PRICE"]["fulfilled"], f"commercial.recommendation:{b1_id}"),
            "b1_hold_contrib": (b1_c["alternatives"]["HOLD_CURRENT_PRICE"]["contrib"], f"commercial.recommendation:{b1_id}"),
            "b1_match_fulfilled": (b1_c["alternatives"]["MATCH_COMPETITOR"]["fulfilled"], f"commercial.recommendation:{b1_id}"),
            "b1_match_contrib": (b1_c["alternatives"]["MATCH_COMPETITOR"]["contrib"], f"commercial.recommendation:{b1_id}"),
            "b1_match_net_low": (b1_c["alternatives"]["MATCH_COMPETITOR"]["net_low"], f"commercial.recommendation:{b1_id}"),
            "b2_base_winner": (b2b_c["selected_action"], f"commercial.recommendation:{b2b_c['recommendation_id']}"),
            "b2_resv_winner": (b2r_c["selected_action"], f"commercial.recommendation:{b2r_c['recommendation_id']}"),
            "b2_resv_usable_atp": (cases["B2_RESV"]["layer_a_raw"]["on_hand"] - cases["B2_RESV"]["layer_a_raw"]["active_reservation"], f"facts.stock_snapshot+inventory.reservation:{cases['B2_RESV']['layer_a_raw']['sku']}"),
        },
        "C": {
            "old_gbp_kg": (cases["C"]["commodity_observed"]["old_gbp_kg"], f"commodity.market_quote:{cases['C']['commodity_observed']['old_quote_id']}"),
            "new_gbp_kg": (cases["C"]["commodity_observed"]["new_gbp_kg"], f"commodity.market_quote:{cases['C']['commodity_observed']['new_quote_id']}"),
            "projected_unit_cost": (cases["C"]["commodity_observed"]["projected_unit_cost"], f"commodity.cost_estimate:{cases['C']['commodity_observed']['estimate_id']}"),
            "hold_contrib": (c_c["alternatives"]["HOLD_CURRENT_PRICE"]["contrib"], f"commercial.recommendation:{c_id}"),
            "match_admissible": (c_c["alternatives"]["MATCH_COMPETITOR"]["admissible"], f"commercial.recommendation:{c_id}"),
        },
        "D": {
            "fulfilled_units": (d_p["fulfilled_units"], f"promotion.recommendation:{d_pid}"),
            "funding_applied": (d_p["funding_applied"], f"promotion.recommendation:{d_pid}"),
            "baseline_contribution": (d_base_derived, f"derived_from_raw:{d_pid}"),
            "net_contribution": (d_p["net_contribution"], f"promotion.recommendation:{d_pid}"),
            "delta_vs_baseline": (d_p["delta_vs_baseline"], f"promotion.recommendation:{d_pid}"),
            "break_even_units": (d_p["break_even_units"], f"promotion.recommendation:{d_pid}"),
            "budget_exposure": (d_p["reservation_amount"], f"promotion.budget_reservation:{d_pid}"),
        },
        "E": {
            "funded_net": (ef_c["net_contribution"], f"promotion.recommendation:{ef_c['recommendation_id']}"),
            "funded_delta": (ef_c["delta_vs_baseline"], f"promotion.recommendation:{ef_c['recommendation_id']}"),
            "funded_funding": (ef_c["funding_applied"], f"promotion.recommendation:{ef_c['recommendation_id']}"),
            "unfunded_net": (eu_c["net_contribution"], f"promotion.recommendation:{eu_c['recommendation_id']}"),
            "unfunded_delta": (eu_c["delta_vs_baseline"], f"promotion.recommendation:{eu_c['recommendation_id']}"),
            "unfunded_funding": (eu_c["funding_applied"], f"promotion.recommendation:{eu_c['recommendation_id']}"),
        },
        "F": {
            "competitive_match_price": (f_c["alternatives"]["MATCH_COMPETITOR"]["price"], f"commercial.recommendation:{f_id}"),
            "projected_unit_cost": (f_c["alternatives"]["HOLD_WITH_TRANSFER"]["unit_cost"], f"commercial.recommendation:{f_id}"),
            "hold_contrib": (f_c["alternatives"]["HOLD_CURRENT_PRICE"]["contrib"], f"commercial.recommendation:{f_id}"),
            "hold_tx_fulfilled": (f_c["alternatives"]["HOLD_WITH_TRANSFER"]["fulfilled"], f"commercial.recommendation:{f_id}"),
            "hold_tx_net_low": (f_c["alternatives"]["HOLD_WITH_TRANSFER"]["net_low"], f"commercial.recommendation:{f_id}"),
            "hold_tx_net_high": (f_c["alternatives"]["HOLD_WITH_TRANSFER"]["net_high"], f"commercial.recommendation:{f_id}"),
            "match_tx_net_low": (f_c["alternatives"]["MATCH_WITH_TRANSFER"]["net_low"], f"commercial.recommendation:{f_id}"),
            "match_tx_net_high": (f_c["alternatives"]["MATCH_WITH_TRANSFER"]["net_high"], f"commercial.recommendation:{f_id}"),
        },
        "H": {
            "historical_v1_net": (h_v1["net_contribution"], f"promotion.recommendation:{h_v1['recommendation_id']}"),
            "revised_v2_net": (h_v2["net_contribution"], f"promotion.recommendation:{h_v2['recommendation_id']}"),
            "revised_v2_cost": (cases["H"]["revised_v2_unit_cost"], f"core.product:{h_v2['sku']}"),
        },
    }


def _norm_money_str(v: Any) -> str:
    s = str(v or "").strip().replace("£", "").replace(",", "").replace(" ", "")
    return s


def _money_eq(expected: Any, observed_dom: Any) -> bool:
    try:
        return q2(Decimal(_norm_money_str(expected))) == q2(Decimal(_norm_money_str(observed_dom)))
    except Exception:
        return False


def _is_nonempty_id(v: Any) -> bool:
    return isinstance(v, str) and len(v.strip()) > 0 and v.strip().lower() not in {"none", "null", "00000000-0000-0000-0000-000000000000"}


def evaluate_bundle(
    bundle: dict[str, Any],
    contract: dict[str, Any],
    *,
    backend_only_diagnostic: bool = False,
) -> dict[str, Any]:
    """Unified mandatory acceptance evaluator (R3C-R3 five-way consistency)."""
    checks: list[dict[str, Any]] = []
    coverage_rows: list[dict[str, Any]] = []
    recomp_rows: list[dict[str, Any]] = []

    def add_check(check_id: str, case_id: str, expected: Any, observed: Any, *, source: str = "", rule: str = "exact_eq") -> bool:
        ok = (expected == observed) if type(expected) is type(observed) else (str(expected) == str(observed) and not isinstance(expected, bool) and not isinstance(observed, bool))
        checks.append({
            "check_id": check_id, "case_id": case_id,
            "expected": expected, "observed": observed,
            "source": source, "rule": rule, "passed": bool(ok),
        })
        return bool(ok)

    # 1. Exhaustive contract financial coverage (C vs D)
    obs_map = _extract_observed_financial_map(bundle)
    mandatory_total = 0
    mandatory_evaluated = 0
    missing_mandatory = 0
    unknown_mandatory = 0
    failed_mandatory = 0
    for cid, schema in MANDATORY_FINANCIAL_FIELDS.items():
        c_exp = contract["cases"][cid]["expected_financials"]
        c_obs = obs_map.get(cid, {})
        for fname in schema.keys():
            mandatory_total += 1
            if fname not in c_exp or fname not in c_obs:
                missing_mandatory += 1
                coverage_rows.append({"case": cid, "path": f"cases.{cid}.expected_financials.{fname}", "expected": c_exp.get(fname), "observed": None, "source": "MISSING", "rule": "exact_typed_eq", "verdict": "FAIL"})
                add_check(f"CONTRACT_{cid}_{fname}", cid, c_exp.get(fname), None, source="MISSING", rule="exact_typed_eq")
                failed_mandatory += 1
                continue
            exp_val = c_exp[fname]
            obs_val, obs_src = c_obs[fname]
            mandatory_evaluated += 1
            if not obs_src or ":" not in obs_src:
                ok = False
                rule_name = "exact_typed_eq_with_provenance"
            else:
                ok = (type(exp_val) is type(obs_val)) and (exp_val == obs_val)
                rule_name = "exact_typed_eq"
            if not ok:
                failed_mandatory += 1
            coverage_rows.append({
                "case": cid, "path": f"cases.{cid}.expected_financials.{fname}",
                "expected": exp_val, "observed": obs_val, "source": obs_src,
                "rule": rule_name, "verdict": "PASS" if ok else "FAIL",
            })
            add_check(f"CONTRACT_{cid}_{fname}", cid, exp_val, obs_val, source=obs_src, rule=rule_name)

    cases = bundle["cases"]
    live_wv = bundle.get("world_version_live")

    # 2. Actions, prohibited actions, authorities & execution-disabled
    add_check("ACTION_A", "A", contract["cases"]["A"]["expected_final_action"], cases["A"]["layer_c_observed"]["selected_action"], source="commercial.recommendation")
    add_check("ACTION_B1", "B", contract["cases"]["B"]["expected_final_action"], cases["B1"]["layer_c_observed"]["selected_action"], source="commercial.recommendation")
    add_check("ACTION_C", "C", contract["cases"]["C"]["expected_final_action"], cases["C"]["layer_c_observed"]["selected_action"], source="commercial.recommendation")
    add_check("ACTION_D_PROMO", "D", contract["cases"]["D"]["expected_final_action"], cases["D"]["layer_c_observed"]["promotion"]["action"], source="promotion.recommendation")
    add_check("ACTION_D_COMM", "D", contract["cases"]["D"]["expected_commercial_action"], cases["D"]["layer_c_observed"]["commercial"]["selected_action"], source="commercial.recommendation")
    add_check("ACTION_E_FUNDED", "E", contract["cases"]["E"]["expected_final_action_funded"], cases["E"]["funded"]["layer_c"]["action"], source="promotion.recommendation")
    add_check("ACTION_E_UNFUNDED", "E", contract["cases"]["E"]["expected_final_action_unfunded"], cases["E"]["unfunded"]["layer_c"]["action"], source="promotion.recommendation")
    add_check("ACTION_F", "F", contract["cases"]["F"]["expected_final_action"], cases["F"]["layer_c_observed"]["selected_action"], source="commercial.recommendation")
    add_check("PROMO_VETO_F", "F", contract["cases"]["F"]["expected_promo_veto"], cases["F"]["promo_veto_action"], source="agents.promotion")
    add_check("PROMO_EXCLUDED_F", "F", False, "PROMOTE" in cases["F"]["layer_c_observed"]["alternatives"], source="commercial.recommendation")
    add_check("EXEC_DISABLED_D", "D", "DISABLED_NO_PROMOTION_EXECUTED", cases["D"]["layer_c_observed"]["promotion"]["execution_status"], source="promotion.recommendation")
    add_check("EXEC_DISABLED_F", "F", "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED", cases["F"]["layer_c_observed"]["execution_status"], source="commercial.recommendation")

    # 3. R3-D01: INDEPENDENT RAW (Layer A) -> EXPECTED (Layer B) -> OBSERVED (Layer C) RECOMPUTATION!
    # Commercial cases: A, B1, B2_BASE, B2_RESV, C, F
    for cid in ("A", "B1", "B2_BASE", "B2_RESV", "C", "F"):
        cobj = cases[cid]
        la = cobj.get("layer_a_raw")
        lc = cobj["layer_c_observed"]
        if not isinstance(la, dict):
            add_check(f"RAW_PRESENT_{cid}", cid, True, False, source="layer_a_raw", rule="raw_evidence_required")
            continue
        add_check(f"RAW_PRESENT_{cid}", cid, True, True, source="layer_a_raw", rule="raw_evidence_required")
        # World & SKU consistency between Layer A and Layer C
        add_check(f"RAW_SKU_MATCH_{cid}", cid, la.get("sku"), lc.get("sku"), source="layer_a_raw vs layer_c_observed")
        add_check(f"RAW_WORLD_MATCH_{cid}", cid, la.get("world_version"), lc.get("world_version"), source="layer_a_raw vs layer_c_observed")
        if cid in ("A", "B1", "C", "F"):
            add_check(f"WORLD_LIVE_MATCH_{cid}", cid, live_wv, lc.get("world_version"), source="world_version_live vs layer_c_observed")

        # Independent Competitive 9p price-point derivation from RAW competitor price (R3-D06!)
        raw_comp_p = la.get("competitor_price")
        if raw_comp_p is None:
            add_check(f"RAW_COMP_PRICE_PRESENT_{cid}", cid, True, False, source="layer_a_raw.competitor_price")
            continue
        indep_match_p = indep_price_point_at_or_below(Decimal(str(raw_comp_p)))
        obs_match_p_str = lc["alternatives"]["MATCH_COMPETITOR"]["price"]
        add_check(f"INDEP_COMP_PRICE_RULE_{cid}", cid, str(indep_match_p), str(q2(Decimal(str(obs_match_p_str)))), source="raw.competitor_price -> indep_price_point_at_or_below", rule="9p_ending_floor")

        # Determine independent unit cost (commodity-adjusted for C and F!)
        raw_unit_cost = la.get("unit_cost")
        if raw_unit_cost is None:
            add_check(f"RAW_UNIT_COST_PRESENT_{cid}", cid, True, False, source="layer_a_raw.unit_cost")
            continue
        eff_unit_cost = Decimal(str(raw_unit_cost))
        if cid in ("C", "F"):
            cmdt_raw = cobj.get("commodity_layer_a_raw")
            if not isinstance(cmdt_raw, dict):
                add_check(f"RAW_CMDT_PRESENT_{cid}", cid, True, False, source="commodity_layer_a_raw")
            else:
                add_check(f"RAW_CMDT_PRESENT_{cid}", cid, True, True, source="commodity_layer_a_raw")
                cmdt_exp = compute_commodity_expected(cmdt_raw)
                eff_unit_cost = Decimal(cmdt_exp["projected_unit_cost"])
                if cid == "C":
                    add_check("RECOMP_C_old_gbp_kg", "C", cmdt_exp["old_gbp_kg"], cobj["commodity_observed"]["old_gbp_kg"], source="commodity_layer_a_raw -> compute_commodity_expected")
                    add_check("RECOMP_C_new_gbp_kg", "C", cmdt_exp["new_gbp_kg"], cobj["commodity_observed"]["new_gbp_kg"], source="commodity_layer_a_raw -> compute_commodity_expected")
                    add_check("RECOMP_C_proj_cost", "C", cmdt_exp["projected_unit_cost"], cobj["commodity_observed"]["projected_unit_cost"], source="commodity_layer_a_raw -> compute_commodity_expected")
                else:
                    add_check("RECOMP_F_proj_cost", "F", cmdt_exp["projected_unit_cost"], lc["alternatives"]["HOLD_WITH_TRANSFER"]["unit_cost"], source="commodity_layer_a_raw -> compute_commodity_expected")
                recomp_rows.append({"case_id": cid, "domain": "commodity", "recomputed": cmdt_exp})

        # Usable location stock, hold/match demand, and transfer lines from raw evidence
        loc_stock = {str(k): int(v) for k, v in (la.get("location_stock") or {}).items()}
        hold_loc_dem = {str(k): int(v) for k, v in (la.get("hold_location_demand") or {}).items()}
        match_loc_dem = {str(k): int(v) for k, v in (la.get("match_location_demand") or {}).items()}
        tx_lines = [(str(t[0]), str(t[1]), int(t[2])) for t in (la.get("transfer_lines") or [])]
        if not loc_stock or not hold_loc_dem or not match_loc_dem:
            add_check(f"RECOMP_RAW_DIMS_{cid}", cid, True, False, source="layer_a_raw.location_stock/demand")
            continue

        comm_exp = compute_commercial_expected(
            current_price=Decimal(str(la["regular_price"])),
            match_price=indep_match_p,
            unit_cost=eff_unit_cost,
            location_stock=loc_stock,
            hold_location_demand=hold_loc_dem,
            match_location_demand=match_loc_dem,
            transfer_lines=tx_lines,
            transfer_unit_cost_low=Decimal(str(la.get("transfer_unit_cost_low", "0.12"))),
            transfer_unit_cost_high=Decimal(str(la.get("transfer_unit_cost_high", "0.32"))),
            halo_per_extra_unit=Decimal(str(la.get("kvi_halo_margin_per_extra_unit", "0.30"))),
            min_gross_margin_pct=Decimal(str(la.get("min_gross_margin_pct", "10.0"))),
        )
        recomp_rows.append({"case_id": cid, "domain": "commercial", "expected_winner": comm_exp["expected_winner"], "alternatives": comm_exp["alternatives"]})
        add_check(f"RECOMP_{cid}_WINNER", cid, comm_exp["expected_winner"], lc["selected_action"], source="layer_a_raw -> compute_commercial_expected")
        for act_name, exp_a in comm_exp["alternatives"].items():
            obs_a = lc["alternatives"].get(act_name)
            if obs_a is None:
                add_check(f"RECOMP_{cid}_{act_name}_PRESENT", cid, True, False, source="commercial.alternative")
                continue
            add_check(f"RECOMP_{cid}_{act_name}_UNIT_COST", cid, str(q4(eff_unit_cost)), str(q4(Decimal(str(obs_a["unit_cost"])))), source="layer_a_raw -> commercial.alternative")
            add_check(f"RECOMP_{cid}_{act_name}_FULFILLED", cid, exp_a["fulfilled"], int(obs_a["fulfilled"]), source="layer_a_raw -> commercial.alternative")
            add_check(f"RECOMP_{cid}_{act_name}_CONTRIB", cid, exp_a["contrib"], str(q2(Decimal(str(obs_a["contrib"])))), source="layer_a_raw -> commercial.alternative")
            add_check(f"RECOMP_{cid}_{act_name}_ADMISSIBLE", cid, bool(exp_a["admissible"]), bool(obs_a["admissible"]), source="layer_a_raw -> commercial.alternative")
            if act_name != "HOLD_CURRENT_PRICE":
                add_check(f"RECOMP_{cid}_{act_name}_NET_LOW", cid, exp_a["net_low"], str(q2(Decimal(str(obs_a["net_low"])))), source="layer_a_raw -> commercial.alternative")
                add_check(f"RECOMP_{cid}_{act_name}_NET_HIGH", cid, exp_a["net_high"], str(q2(Decimal(str(obs_a["net_high"])))), source="layer_a_raw -> commercial.alternative")

    # Promotion cases: D, E_FUNDED, E_UNFUNDED, H_V1, H_V2
    promo_recomp_targets = [
        ("D", cases["D"].get("layer_a_raw"), cases["D"]["layer_c_observed"]["promotion"]),
        ("E_FUNDED", cases["E"]["funded"].get("layer_a"), cases["E"]["funded"]["layer_c"]),
        ("E_UNFUNDED", cases["E"]["unfunded"].get("layer_a"), cases["E"]["unfunded"]["layer_c"]),
        ("H_V1", cases["H"].get("v1_layer_a_raw"), cases["H"]["historical_v1"]),
        ("H_V2", cases["H"].get("v2_layer_a_raw"), cases["H"]["revised_v2"]),
    ]
    for ptag, p_raw, p_obs in promo_recomp_targets:
        if not isinstance(p_raw, dict):
            add_check(f"RAW_PRESENT_{ptag}", ptag, True, False, source="layer_a_raw", rule="promo_raw_evidence_required")
            continue
        add_check(f"RAW_PRESENT_{ptag}", ptag, True, True, source="layer_a_raw", rule="promo_raw_evidence_required")
        p_exp = compute_promo_expected(p_raw)
        recomp_rows.append({"case_id": ptag, "domain": "promotion", "recomputed": p_exp})
        add_check(f"RECOMP_{ptag}_REGULAR_PRICE", ptag, str(q2(Decimal(str(p_raw["regular_price"])))), str(q2(Decimal(str(p_obs["regular_price"])))), source="layer_a_raw -> promotion.recommendation")
        add_check(f"RECOMP_{ptag}_PROMO_PRICE", ptag, str(q2(Decimal(str(p_raw["promo_price"])))), str(q2(Decimal(str(p_obs["promo_price"])))), source="layer_a_raw -> promotion.recommendation")
        add_check(f"RECOMP_{ptag}_FIXED_COST", ptag, str(q2(Decimal(str(p_raw["fixed_cost"])))), str(q2(Decimal(str(p_obs["fixed_cost"])))), source="layer_a_raw -> promotion.recommendation")
        add_check(f"RECOMP_{ptag}_STOCK", ptag, int(p_raw["available_stock"]), int(p_obs["available_stock_units"]), source="layer_a_raw -> promotion.recommendation")
        add_check(f"RECOMP_{ptag}_FULFILLED", ptag, p_exp["fulfilled_units"], int(p_obs["fulfilled_units"]), source="layer_a_raw -> compute_promo_expected")
        add_check(f"RECOMP_{ptag}_FUNDING", ptag, p_exp["funding_applied"], str(q2(Decimal(str(p_obs["funding_applied"])))), source="layer_a_raw -> compute_promo_expected")
        add_check(f"RECOMP_{ptag}_NET", ptag, p_exp["net_contribution"], str(q2(Decimal(str(p_obs["net_contribution"])))), source="layer_a_raw -> compute_promo_expected")
        add_check(f"RECOMP_{ptag}_DELTA", ptag, p_exp["delta_vs_baseline"], str(q2(Decimal(str(p_obs["delta_vs_baseline"])))), source="layer_a_raw -> compute_promo_expected")
        add_check(f"RECOMP_{ptag}_BREAK_EVEN", ptag, p_exp["break_even_units"], int(p_obs["break_even_units"]) if p_obs.get("break_even_units") is not None else None, source="layer_a_raw -> compute_promo_expected")
        if p_obs.get("reservation_amount") is not None:
            add_check(f"RECOMP_{ptag}_BUDGET_EXPOSURE", ptag, p_exp["budget_exposure"], str(q2(Decimal(str(p_obs["reservation_amount"])))), source="layer_a_raw -> promotion.budget_reservation")

    # 4. R3-D02: Complete agent participation & upstream lineage across ALL logical cases!
    add_check("NO_DIRECT_SQL_COMP_INSERT", "GLOBAL", 0, int(bundle["agent_provenance"]["direct_sql_competitive_inserts"]), source="static_runner_check")
    prov_records = bundle["agent_provenance"]["records"]
    prov_by_case: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for rec in prov_records:
        cid_r = str(rec.get("case_id", ""))
        ag_r = str(rec.get("agent", ""))
        prov_by_case.setdefault(cid_r, {}).setdefault(ag_r, []).append(rec)

    for cid, req_agents in REQUIRED_LOGICAL_PROV_CASES.items():
        obs_map_c = prov_by_case.get(cid, {})
        missing_ags = [a for a in req_agents if not obs_map_c.get(a)]
        add_check(f"AGENTS_ACTIVE_{cid}", cid, sorted(req_agents), sorted(a for a in req_agents if a not in missing_ags), source="agent_provenance")
        for a in req_agents:
            recs_a = obs_map_c.get(a, [])
            if not recs_a:
                continue
            r0 = recs_a[0]
            has_ep = isinstance(r0.get("entry_point"), str) and "." in r0.get("entry_point", "")
            has_ev = _is_nonempty_id(r0.get("persisted_id")) or _is_nonempty_id(r0.get("action")) or _is_nonempty_id(r0.get("outcome"))
            add_check(f"PROV_ENTRY_{cid}_{a}", cid, True, has_ep and has_ev, source="agent_provenance", rule="entry_point_and_evidence_required")
            if cid in ("A", "B1", "C", "D", "F", "H"):
                add_check(f"PROV_WORLD_{cid}_{a}", cid, live_wv, r0.get("world_version"), source="agent_provenance.world_version")

    # Upstream lineage checks (including Case F inventory_ref_id, competitive_ref_id, commodity_ref_id!)
    add_check("FORECAST_LINKED_A", "A", cases["A"]["forecast"]["run_id"], cases["A"]["layer_c_observed"]["forecast_run_id"], source="commercial.recommendation")
    add_check("FORECAST_LINKED_F", "F", cases["F"]["forecast"]["run_id"], cases["F"]["layer_c_observed"]["forecast_run_id"], source="commercial.recommendation")
    add_check("COMMODITY_REF_C", "C", cases["C"]["commodity_observed"]["estimate_id"], cases["C"]["layer_c_observed"]["commodity_ref_id"], source="commercial.recommendation")
    add_check("COMMODITY_REF_F", "F", cases["F"]["commodity_estimate_id"], cases["F"]["layer_c_observed"]["commodity_ref_id"], source="commercial.recommendation")
    add_check("INVENTORY_REF_F_PRESENT", "F", True, _is_nonempty_id(cases["F"]["layer_c_observed"].get("inventory_ref_id")), source="commercial.recommendation.inventory_ref_id")
    # R4-D02 & FINAL-CF01: MANDATORY Inventory transfer quantity, locations, donor stock & lineage for Case F
    f_inv_obs = cases["F"].get("inventory_observed")
    if not isinstance(f_inv_obs, dict):
        add_check("INVENTORY_OBSERVED_F_PRESENT", "F", True, False, source="cases.F.inventory_observed", rule="mandatory_evidence_required")
    else:
        add_check("INVENTORY_OBSERVED_F_PRESENT", "F", True, True, source="cases.F.inventory_observed", rule="mandatory_evidence_required")
        add_check("INVENTORY_REF_F_MATCH", "F", f_inv_obs.get("recommendation_id"), cases["F"]["layer_c_observed"].get("inventory_ref_id"), source="inventory.recommendation vs commercial.recommendation")
        add_check("INVENTORY_REF_F_SKU", "F", cases["F"]["layer_c_observed"]["sku"], f_inv_obs.get("sku"), source="inventory.recommendation.sku")
        add_check("INVENTORY_REF_F_WORLD", "F", live_wv, f_inv_obs.get("world_version"), source="inventory.recommendation.world_version")
        f_tx_lines = cases["F"]["layer_a_raw"].get("transfer_lines") or []
        f_tx_qty_sum = sum(int(t[2]) for t in f_tx_lines)
        f_prop_qty = f_inv_obs.get("proposed_qty")
        add_check("INVENTORY_QTY_F_MATCH", "F", f_tx_qty_sum, int(f_prop_qty) if f_prop_qty is not None else None, source="inventory.recommendation.proposed_qty vs layer_a_raw.transfer_lines")
        add_check("INVENTORY_LOC_F_DONOR", "F", str(f_tx_lines[0][0]) if len(f_tx_lines) == 1 else None, f_inv_obs.get("source_location_id"), source="inventory.recommendation.source_location_id")
        add_check("INVENTORY_LOC_F_DEST", "F", str(f_tx_lines[0][1]) if len(f_tx_lines) == 1 else None, f_inv_obs.get("destination_location_id"), source="inventory.recommendation.destination_location_id")
        add_check("INVENTORY_SCENARIO_F_MATCH", "F", cases["F"]["layer_a_raw"].get("scenario_id"), f_inv_obs.get("scenario_id"), source="inventory.recommendation.scenario_id")
        f_loc_stk = cases["F"]["layer_a_raw"].get("location_stock") or {}
        donor_ok = len(f_tx_lines) == 1 and int(f_loc_stk.get(str(f_tx_lines[0][0]), -1)) >= int(f_tx_lines[0][2])
        add_check("INVENTORY_DONOR_SUFFICIENT_F", "F", True, donor_ok, source="facts.stock_snapshot vs transfer_qty")
    add_check("COMPETITIVE_REF_F_PRESENT", "F", True, _is_nonempty_id(cases["F"]["layer_c_observed"].get("competitive_ref_id")), source="commercial.recommendation.competitive_ref_id")
    if not isinstance(cases["F"].get("competitive_observed"), dict):
        add_check("COMPETITIVE_OBSERVED_F_PRESENT", "F", True, False, source="cases.F.competitive_observed", rule="mandatory_evidence_required")
    else:
        add_check("COMPETITIVE_REF_F_MATCH", "F", cases["F"]["competitive_observed"].get("id"), cases["F"]["layer_c_observed"].get("competitive_ref_id"), source="recs.recommendation vs commercial.recommendation")
    add_check("PROMO_REF_D", "D", cases["D"]["layer_c_observed"]["promotion"]["recommendation_id"], cases["D"]["layer_c_observed"]["commercial"]["promotion_ref_id"], source="commercial.recommendation")

    # R3-D06, R4-D01 & FINAL-CF01: MANDATORY Demand response, SQL historical sales & baseline forecast reconciliation!
    for cid in REQUIRED_DEMAND_PROV_CASES:
        dp = cases[cid].get("demand_response_provenance")
        if not isinstance(dp, dict):
            add_check(f"DEMAND_PROVENANCE_TAGGED_{cid}", cid, "EXPLICIT_SCENARIO_ASSUMPTION", None, source="demand_response_provenance")
            continue
        add_check(f"DEMAND_PROVENANCE_TAGGED_{cid}", cid, "EXPLICIT_SCENARIO_ASSUMPTION", dp.get("source_kind"), source="demand_response_provenance")
        pr = dp.get("price_response_evidence")
        mb = dp.get("model_baseline_forecast")
        hr = dp.get("historical_raw")
        if not isinstance(pr, dict) or not isinstance(mb, dict) or not isinstance(hr, dict):
            add_check(f"DEMAND_SCHEMA_COMPLETE_{cid}", cid, True, False, source="demand_response_provenance", rule="mandatory_evidence_required")
            continue
        add_check(f"DEMAND_MODEL_NOT_CONFUSED_{cid}", cid, False, pr.get("model_generated"), source="demand_response_provenance.price_response_evidence.model_generated")
        add_check(f"DEMAND_BASELINE_FC_RUN_{cid}", cid, cases[cid]["forecast"]["run_id"], mb.get("run_id"), source="demand_response_provenance.model_baseline_forecast.run_id")
        hr_stores = hr.get("units_by_store")
        hr_store_sum = sum(int(v) for v in hr_stores.values()) if isinstance(hr_stores, dict) and hr_stores else None
        add_check(f"DEMAND_HIST_TOTAL_{cid}", cid, hr_store_sum, hr.get("total_units"), source="historical_raw.total_units vs sum(units_by_store)")
        daily_rows_map = hr.get("daily_rows_by_store")
        if not isinstance(daily_rows_map, dict) or not isinstance(hr_stores, dict) or not hr_stores:
            add_check(f"DEMAND_HIST_DAILY_ROWS_{cid}", cid, True, False, source="facts.sales_daily SQL readback", rule="mandatory_evidence_required")
        else:
            daily_ok = all(isinstance(daily_rows_map.get(sk), list) and len(daily_rows_map[sk]) > 0 and sum(int(x["units"]) for x in daily_rows_map[sk]) == int(sv) for sk, sv in hr_stores.items())
            dup_ok = int(hr.get("duplicate_rows", -1)) == 0
            miss_ok = int(hr.get("missing_dates_count", -1)) == 0
            add_check(f"DEMAND_HIST_DAILY_ROWS_{cid}", cid, True, daily_ok and dup_ok and miss_ok, source="facts.sales_daily SQL readback")
        mb_stores = mb.get("units_by_store")
        mb_store_sum = sum(int(v) for v in mb_stores.values()) if isinstance(mb_stores, dict) and mb_stores else None
        add_check(f"DEMAND_FC_TOTAL_{cid}", cid, mb_store_sum, mb.get("total_units"), source="model_baseline_forecast.total_units vs sum(units_by_store)")
        hold_loc_dem = cases[cid]["layer_a_raw"].get("hold_location_demand")
        if not isinstance(hold_loc_dem, dict) or not hold_loc_dem or not isinstance(mb_stores, dict):
            add_check(f"DEMAND_FC_MATCHES_HOLD_{cid}", cid, True, False, source="model_baseline_forecast vs layer_a_raw.hold_location_demand", rule="mandatory_evidence_required")
        else:
            add_check(f"DEMAND_FC_MATCHES_HOLD_{cid}", cid, {str(k): int(v) for k, v in mb_stores.items()}, {str(k): int(v) for k, v in hold_loc_dem.items()}, source="model_baseline_forecast vs layer_a_raw.hold_location_demand")
        pps = mb.get("persisted_points_sum")
        add_check(f"DEMAND_FC_SQL_POINTS_{cid}", cid, int(pps) if pps is not None else "__MISSING__", mb.get("total_units"), source="forecasting.daily_forecast SQL points sum", rule="mandatory_evidence_required")
        pr_stores = pr.get("units_by_store")
        if not isinstance(pr_stores, dict) or not pr_stores:
            add_check(f"DEMAND_PRICE_RESP_TOTAL_{cid}", cid, True, False, source="price_response_evidence.units_by_store", rule="mandatory_evidence_required")
        else:
            add_check(f"DEMAND_PRICE_RESP_TOTAL_{cid}", cid, sum(int(v) for v in pr_stores.values()), pr.get("total_units"), source="price_response_evidence.total_units vs sum(units_by_store)")

    # 5. R3-D03: Approval, Reservation, Event, Delivery, Receipt & Historical Revision State!
    d_promo = cases["D"]["layer_c_observed"]["promotion"]
    d_comm = cases["D"]["layer_c_observed"]["commercial"]
    d_state = cases["D"].get("approval_state")
    add_check("STATE_D_PROMO_APPROVED", "D", "APPROVED", d_promo.get("status"), source="promotion.recommendation.status")
    add_check("STATE_D_WORLD_LIVE", "D", live_wv, d_promo.get("world_version"), source="promotion.recommendation.world_version")
    add_check("STATE_D_COMM_WORLD_LIVE", "D", live_wv, d_comm.get("world_version"), source="commercial.recommendation.world_version")
    if not isinstance(d_state, dict):
        add_check("STATE_D_APPROVAL_PRESENT", "D", True, False, source="cases.D.approval_state")
    else:
        add_check("STATE_D_APPROVAL_PRESENT", "D", True, True, source="cases.D.approval_state")
        add_check("STATE_D_DECISION_COUNT", "D", 1, int(d_state.get("decision_count", -1)), source="promotion.decision")
        add_check("STATE_D_DECISION_OUTCOME", "D", "APPROVED", d_state.get("decision_outcome"), source="promotion.decision.decision")
        add_check("STATE_D_DECISION_ACTOR", "D", "simulated:demo.category.director", d_state.get("decided_by"), source="promotion.decision.decided_by")
        # R4-D03: Enforce authorized director role & duplicate-copy consistency across approval_state, promo, and oracle!
        add_check("STATE_D_DECISION_ROLE", "D", "category_director", d_state.get("decided_role"), source="promotion.decision.decided_role")
        add_check("STATE_D_PROMO_STATUS_MATCH", "D", d_promo.get("status"), d_state.get("promotion_status"), source="approval_state.promotion_status vs promotion.recommendation.status")
        add_check("STATE_D_RESV_STATUS_MATCH", "D", d_promo.get("reservation_status"), d_state.get("reservation_status"), source="approval_state.reservation_status vs promotion.budget_reservation.status")
        d_resv_exp = compute_promo_expected(cases["D"]["layer_a_raw"])["budget_exposure"] if isinstance(cases["D"].get("layer_a_raw"), dict) else d_promo.get("reservation_amount")
        add_check("STATE_D_RESV_AMOUNT_MATCH", "D", str(q2(Decimal(str(d_resv_exp)))), str(q2(Decimal(str(d_state.get("reservation_amount"))))) if d_state.get("reservation_amount") is not None else None, source="approval_state.reservation_amount vs independent budget_exposure")
        add_check("STATE_D_RESV_AMOUNT_DUP_MATCH", "D", str(q2(Decimal(str(d_promo.get("reservation_amount"))))) if d_promo.get("reservation_amount") is not None else None, str(q2(Decimal(str(d_state.get("reservation_amount"))))) if d_state.get("reservation_amount") is not None else None, source="approval_state.reservation_amount vs promotion.budget_reservation")
        add_check("STATE_D_ESCALATION_FLAG", "D", bool(d_promo.get("requires_escalation")), bool(d_state.get("requires_escalation")), source="promotion.recommendation.requires_escalation")
        add_check("STATE_D_RESV_STATUS", "D", "RESERVED", d_promo.get("reservation_status"), source="promotion.budget_reservation.status")
        add_check("STATE_D_EVENT_TYPE", "D", "promotion.recommendation.decided.v1", d_state.get("outbox_event_type"), source="events.outbox.event_type")
        add_check("STATE_D_EVENT_PRESENT", "D", True, _is_nonempty_id(d_state.get("outbox_event_id")), source="events.outbox.event_id")
        add_check("STATE_D_DELIVERY_PRESENT", "D", True, _is_nonempty_id(d_state.get("delivery_id")), source="events.delivery.delivery_id")
        add_check("STATE_D_RECEIPT_COUNT", "D", 1, int(d_state.get("receipt_count", -1)), source="events.consumer_receipt")
        add_check("STATE_D_RECEIPT_EFFECT_REF", "D", f"COMM_REC:{d_comm['recommendation_id']}", d_state.get("receipt_effect_ref"), source="events.consumer_receipt.effect_ref")
        add_check("STATE_D_COMM_PROMO_REF", "D", d_promo["recommendation_id"], d_state.get("downstream_comm_promotion_ref_id"), source="commercial.recommendation.evidence_snapshot")
        add_check("STATE_D_AUDIT_VALID", "D", True, bool(d_state.get("audit_valid")), source="audit.log")

    # Case H recovery, redelivery, historical v1/v2 state & distinct revisions
    ch = cases["H"]
    hv1, hv2 = ch["historical_v1"], ch["revised_v2"]
    add_check("STATE_H_V1_APPROVED", "H", "APPROVED", hv1.get("status"), source="promotion.recommendation(v1).status")
    add_check("STATE_H_V2_PENDING", "H", "PENDING", hv2.get("status"), source="promotion.recommendation(v2).status")
    add_check("STATE_H_DISTINCT_IDS", "H", True, _is_nonempty_id(hv1.get("recommendation_id")) and _is_nonempty_id(hv2.get("recommendation_id")) and hv1.get("recommendation_id") != hv2.get("recommendation_id"), source="promotion.recommendation")
    add_check("STATE_H_DISTINCT_CHECKSUMS", "H", True, hv1.get("content_checksum") != hv2.get("content_checksum"), source="promotion.recommendation.content_checksum")
    add_check("STATE_H_V1_REV", "H", 1, int(hv1.get("campaign_revision", -1)), source="promotion.recommendation(v1).campaign_revision")
    add_check("STATE_H_V2_REV", "H", 2, int(hv2.get("campaign_revision", -1)), source="promotion.recommendation(v2).campaign_revision")
    add_check("STATE_H_V1_WORLD_LIVE", "H", live_wv, hv1.get("world_version"), source="promotion.recommendation(v1).world_version")
    add_check("STATE_H_V2_WORLD_LIVE", "H", live_wv, hv2.get("world_version"), source="promotion.recommendation(v2).world_version")
    add_check("STATE_H_V1_DECISION_ACTOR", "H", "simulated:demo.category.director", hv1.get("decided_by"), source="promotion.decision(v1).decided_by")
    add_check("STATE_H_V1_DECISION_ROLE", "H", "category_director", hv1.get("decided_role"), source="promotion.decision(v1).decided_role")
    add_check("STATE_H_V1_DECISION_COUNT", "H", 1, int(hv1.get("decision_count", -1)), source="promotion.decision(v1)")
    add_check("STATE_H_V2_DECISION_COUNT", "H", 0, int(hv2.get("decision_count", -1)), source="promotion.decision(v2)")
    add_check("STATE_H_V1_RESV_STATUS", "H", "RESERVED", hv1.get("reservation_status"), source="promotion.budget_reservation(v1).status")
    add_check("H_W1_ROLLBACK", "H", 0, ch["after_fail_comm_count"], source="commercial.recommendation")
    add_check("H_W3_CLAIMED", "H", 1, int(ch["w3"]["claimed"]), source="events.delivery")
    add_check("H_EXACTLY_ONE_COMM", "H", 1, ch["final_comm_count"], source="commercial.recommendation")
    add_check("H_EXACTLY_ONE_RCPT", "H", 1, ch["final_receipt_count"], source="events.consumer_receipt")
    add_check("H_RECEIPT_EFFECT_REF", "H", f"COMM_REC:{ch['downstream_comm_id']}", ch["receipt_effect_ref"], source="events.consumer_receipt")
    add_check("H_STALE_COST_CODE", "H", "STALE_UNIT_COST_CHANGED", ch["stale_code"], source="promotion_store.record_decision")
    add_check("H_AUDIT_VALID", "H", True, bool(ch["audit"]["valid"]), source="audit.log")

    # 6. Case G real production abstention isolation & state deltas (R3-D05 & R4-D04)
    g_sub = cases["G"]["subcases"]
    add_check("G01_PROD_CONSUMER_ABSTAIN", "G", True, g_sub["G01"]["entry_point"] == "agents.commercial.consumer.handle_commercial_event" and str(g_sub["G01"]["outcome"]).startswith("INSUFFICIENT_EVIDENCE"), source="G01")
    g02_nti = g_sub["G02"].get("non_target_inputs")
    g02_other_ok = isinstance(g02_nti, dict) and len(g02_nti) >= 4 and all(bool(v) for v in g02_nti.values())
    add_check("G02_MISSING_PRICE_ABSTAIN", "G", True, g_sub["G02"]["entry_point"] == "agents.commercial.consumer.handle_commercial_event" and str(g_sub["G02"]["outcome"]).startswith("INSUFFICIENT_EVIDENCE") and g02_other_ok, source="G02", rule="mandatory_non_target_inputs_required")
    add_check("G03_MISSING_STOCK_INCOMPLETE", "G", True, g_sub["G03"]["stock_complete"] is False and str(g_sub["G03"].get("consumer_outcome", "")).startswith("INSUFFICIENT_EVIDENCE"), source="G03")
    add_check("G03_PROMO_VETO_ACTION", "G", True, g_sub["G03"].get("promo_action") in ("VETO_STOCK", "REJECT_NEGATIVE", "NO_ACTION", "INSUFFICIENT_EVIDENCE"), source="G03.promo_action", rule="non_actionable_veto_required")
    add_check("G04_PARTIAL_COVERAGE", "G", True, g_sub["G04"]["stock_complete"] is False and len(g_sub["G04"].get("missing_locations") or []) > 0 and str(g_sub["G04"].get("consumer_outcome", "")).startswith("INSUFFICIENT_EVIDENCE"), source="G04")
    add_check("G05_STALE_QUOTE_FILTERED_BY_PROD", "G", True, bool(g_sub["G05"]["raw_stale_quote_passed_to_prod"]) and g_sub["G05"]["filtered_status"] == "STALE" and g_sub["G05"]["agent_action"] == "INSUFFICIENT_EVIDENCE", source="G05")
    add_check("G06_MISSING_EXPOSURE_ABSTAIN", "G", "INSUFFICIENT_EVIDENCE", g_sub["G06"]["agent_action"], source="G06")
    g07_nti = g_sub["G07"].get("non_target_inputs")
    g07_other_ok = isinstance(g07_nti, dict) and len(g07_nti) >= 4 and all(bool(v) for v in g07_nti.values())
    add_check("G07_FUTURE_FC_INELIGIBLE", "G", True, g_sub["G07"]["eligible_forecast_run"] is None and str(g_sub["G07"]["consumer_outcome"]).startswith("INSUFFICIENT_EVIDENCE") and g07_other_ok, source="G07", rule="mandatory_non_target_inputs_required")
    add_check("G08_MISSING_PROMO_RESP_REJECTED", "G", True, bool(g_sub["G08"]["missing_response_rejected"]), source="G08")
    add_check("G09_RESTORED_POSITIVE", "G", "MATCH_COMPETITOR", g_sub["G09"]["selected_action"], source="G09")
    add_check("G_ZERO_FAB_COMM", "G", 0, g_sub["fabricated_comm_recs"], source="commercial.recommendation")
    add_check("G_ZERO_FAB_RESV", "G", 0, g_sub["fabricated_reservations"], source="promotion.budget_reservation")
    # FINAL-CF01: MANDATORY per-subcase state delta zero-side-effect guards (NO skipping on missing dict/key!)
    for gk in ("G01", "G02", "G03", "G04", "G07"):
        sd = g_sub[gk].get("state_delta")
        if not isinstance(sd, dict):
            add_check(f"{gk}_STATE_DELTA_PRESENT", "G", True, False, source=f"G.{gk}.state_delta", rule="mandatory_evidence_required")
            for fld in ("actionable_comm_recs", "promo_recs", "decisions", "reservations", "commitments", "outbox_events", "receipts"):
                add_check(f"{gk}_DELTA_ZERO_{fld.upper()}", "G", 0, "__MISSING__", source=f"G.{gk}.state_delta.{fld}", rule="mandatory_evidence_required")
        else:
            add_check(f"{gk}_STATE_DELTA_PRESENT", "G", True, True, source=f"G.{gk}.state_delta", rule="mandatory_evidence_required")
            for fld in ("actionable_comm_recs", "promo_recs", "decisions", "reservations", "commitments", "outbox_events", "receipts"):
                val = sd.get(fld)
                add_check(f"{gk}_DELTA_ZERO_{fld.upper()}", "G", 0, int(val) if val is not None else "__MISSING__", source=f"G.{gk}.state_delta.{fld}", rule="mandatory_evidence_required")

    # FINAL-R2 / FINAL-D01: STRICT independent matched restoration evidence reconciliation
    # (NEVER trust summary flags, nonempty-string checks, or exclusion lists!)
    mr = cases["G"].get("matched_restoration")
    if not isinstance(mr, dict):
        add_check("G_MATCHED_RESTORATION_PRESENT", "G", True, False, source="cases.G.matched_restoration", rule="mandatory_evidence_required")
    else:
        add_check("G_MATCHED_RESTORATION_PRESENT", "G", True, True, source="cases.G.matched_restoration", rule="mandatory_evidence_required")
        expected_comm_rest = {
            "G02_RESTORED": ("G02", "PERSISTED_FORECAST_BY_STORE", "PERSISTED_FORECAST_BY_STORE", "MISSING_OUR_PRICE"),
            "G07_RESTORED": ("G07", "MISSING_DEMAND_EVIDENCE", "PERSISTED_FORECAST_BY_STORE", "MISSING_DEMAND"),
        }
        comm_resource_ids: dict[str, str | None] = {}
        for rkey, (exp_sku, exp_b_basis, exp_a_basis, exp_reason_prefix) in expected_comm_rest.items():
            ro = mr.get(rkey)
            if not isinstance(ro, dict):
                add_check(f"{rkey}_PRESENT", "G", True, False, source=f"cases.G.matched_restoration.{rkey}", rule="mandatory_evidence_required")
                comm_resource_ids[rkey] = None
                continue
            add_check(f"{rkey}_PRESENT", "G", True, True, source=f"cases.G.matched_restoration.{rkey}", rule="mandatory_evidence_required")
            b_sku, a_sku = ro.get("before_sku"), ro.get("after_sku")
            wv_r, sc_r = ro.get("world_version"), ro.get("scenario_id")
            add_check(f"{rkey}_BEFORE_SKU", "G", exp_sku, b_sku if isinstance(b_sku, str) and b_sku else None, source=f"matched_restoration.{rkey}.before_sku")
            add_check(f"{rkey}_AFTER_SKU", "G", exp_sku, a_sku if isinstance(a_sku, str) and a_sku else None, source=f"matched_restoration.{rkey}.after_sku")
            add_check(f"{rkey}_WORLD", "G", True, _is_nonempty_id(wv_r), source=f"matched_restoration.{rkey}.world_version")
            add_check(f"{rkey}_SCENARIO", "G", True, _is_nonempty_id(sc_r), source=f"matched_restoration.{rkey}.scenario_id")
            add_check(f"{rkey}_RESTORED_INPUT", "G", True, _is_nonempty_id(ro.get("restored_input")), source=f"matched_restoration.{rkey}.restored_input")
            ab_val = ro.get("abstained_before_restore")
            add_check(f"{rkey}_ABSTAINED_BEFORE", "G", True, type(ab_val) is bool and ab_val is True, source=f"matched_restoration.{rkey}.abstained_before_restore")
            b_out = ro.get("before_outcome")
            add_check(f"{rkey}_BEFORE_OUTCOME", "G", True, isinstance(b_out, str) and b_out.startswith("INSUFFICIENT_EVIDENCE"), source=f"matched_restoration.{rkey}.before_outcome")
            b_reasons = ro.get("before_reason_codes")
            has_exp_reason = isinstance(b_reasons, list) and any(
                isinstance(rc_item, str) and (rc_item == exp_reason_prefix or rc_item.startswith(f"{exp_reason_prefix}:"))
                for rc_item in b_reasons
            )
            add_check(f"{rkey}_BEFORE_REASONS", "G", exp_reason_prefix, exp_reason_prefix if has_exp_reason else b_reasons, source=f"matched_restoration.{rkey}.before_reason_codes", rule="reason_code_prefix_present")
            b_basis = ro.get("before_demand_basis")
            a_basis = ro.get("after_demand_basis")
            add_check(f"{rkey}_BEFORE_DEMAND_BASIS", "G", exp_b_basis, b_basis, source=f"matched_restoration.{rkey}.before_demand_basis")
            add_check(f"{rkey}_AFTER_DEMAND_BASIS", "G", exp_a_basis, a_basis, source=f"matched_restoration.{rkey}.after_demand_basis")
            comp_id = ro.get("competitive_rec_id")
            fc_id = ro.get("forecast_run_id")
            res_id = ro.get("restored_resource_id")
            comm_resource_ids[rkey] = res_id if _is_nonempty_id(res_id) else None
            add_check(f"{rkey}_COMP_REF_ID", "G", True, _is_nonempty_id(comp_id), source=f"matched_restoration.{rkey}.competitive_rec_id")
            add_check(f"{rkey}_FC_RUN_ID", "G", True, _is_nonempty_id(fc_id), source=f"matched_restoration.{rkey}.forecast_run_id")
            add_check(f"{rkey}_RESOURCE_ID", "G", True, _is_nonempty_id(res_id), source=f"matched_restoration.{rkey}.restored_resource_id")
            sel_act = ro.get("selected_action")
            add_check(f"{rkey}_SELECTED_ACTION", "G", "MATCH_COMPETITOR", sel_act, source=f"matched_restoration.{rkey}.selected_action")
            sd_r = ro.get("state_delta")
            acr = sd_r.get("actionable_comm_recs") if isinstance(sd_r, dict) else None
            add_check(f"{rkey}_DELTA_COMM_REC", "G", 1, acr if type(acr) is int else None, source=f"matched_restoration.{rkey}.state_delta.actionable_comm_recs")
            # Authoritative SQL readback reconciliation against persisted commercial.recommendation
            rb = ro.get("sql_readback")
            rb_ok = isinstance(rb, dict)
            add_check(f"{rkey}_SQL_READBACK_PRESENT", "G", True, rb_ok, source=f"matched_restoration.{rkey}.sql_readback", rule="mandatory_evidence_required")
            if rb_ok:
                rb_rec_match = _is_nonempty_id(res_id) and rb.get("recommendation_id") == res_id
                rb_sku_match = rb.get("sku") == exp_sku
                rb_world_match = _is_nonempty_id(wv_r) and rb.get("world_version") == wv_r
                rb_scen_match = _is_nonempty_id(sc_r) and rb.get("scenario_id") == sc_r
                rb_act_match = rb.get("selected_action") == "MATCH_COMPETITOR" and rb.get("selected_action") == sel_act
                rb_comp_match = _is_nonempty_id(comp_id) and rb.get("competitive_ref_id") == comp_id
                rb_fc_match = _is_nonempty_id(fc_id) and rb.get("forecast_run_id") == fc_id
                rb_basis_match = rb.get("demand_basis") == exp_a_basis and rb.get("demand_basis") == a_basis
            else:
                rb_rec_match = rb_sku_match = rb_world_match = rb_scen_match = False
                rb_act_match = rb_comp_match = rb_fc_match = rb_basis_match = False
            add_check(f"{rkey}_SQL_REC_ID_MATCH", "G", res_id if _is_nonempty_id(res_id) else "__MISSING__", rb.get("recommendation_id") if rb_ok else "__MISSING__", source=f"matched_restoration.{rkey}.sql_readback.recommendation_id")
            add_check(f"{rkey}_SQL_SKU_MATCH", "G", exp_sku, rb.get("sku") if rb_ok else "__MISSING__", source=f"matched_restoration.{rkey}.sql_readback.sku")
            add_check(f"{rkey}_SQL_WORLD_MATCH", "G", wv_r if _is_nonempty_id(wv_r) else "__MISSING__", rb.get("world_version") if rb_ok else "__MISSING__", source=f"matched_restoration.{rkey}.sql_readback.world_version")
            add_check(f"{rkey}_SQL_SCENARIO_MATCH", "G", sc_r if _is_nonempty_id(sc_r) else "__MISSING__", rb.get("scenario_id") if rb_ok else "__MISSING__", source=f"matched_restoration.{rkey}.sql_readback.scenario_id")
            add_check(f"{rkey}_SQL_ACTION_MATCH", "G", "MATCH_COMPETITOR", rb.get("selected_action") if rb_ok else "__MISSING__", source=f"matched_restoration.{rkey}.sql_readback.selected_action")
            add_check(f"{rkey}_SQL_COMP_REF_MATCH", "G", comp_id if _is_nonempty_id(comp_id) else "__MISSING__", rb.get("competitive_ref_id") if rb_ok else "__MISSING__", source=f"matched_restoration.{rkey}.sql_readback.competitive_ref_id")
            add_check(f"{rkey}_SQL_FC_RUN_MATCH", "G", fc_id if _is_nonempty_id(fc_id) else "__MISSING__", rb.get("forecast_run_id") if rb_ok else "__MISSING__", source=f"matched_restoration.{rkey}.sql_readback.forecast_run_id")
            add_check(f"{rkey}_SQL_DEMAND_BASIS_MATCH", "G", exp_a_basis, rb.get("demand_basis") if rb_ok else "__MISSING__", source=f"matched_restoration.{rkey}.sql_readback.demand_basis")
            derived_rec = (
                b_sku == exp_sku and a_sku == exp_sku
                and type(ab_val) is bool and ab_val is True
                and isinstance(b_out, str) and b_out.startswith("INSUFFICIENT_EVIDENCE")
                and has_exp_reason
                and b_basis == exp_b_basis and a_basis == exp_a_basis
                and _is_nonempty_id(comp_id) and _is_nonempty_id(fc_id) and _is_nonempty_id(res_id)
                and sel_act == "MATCH_COMPETITOR"
                and type(acr) is int and acr == 1
                and rb_ok and rb_rec_match and rb_sku_match and rb_world_match and rb_scen_match
                and rb_act_match and rb_comp_match and rb_fc_match and rb_basis_match
            )
            add_check(f"{rkey}_DERIVED_RECOVERED", "G", True, derived_rec, source=f"matched_restoration.{rkey}", rule="independently_derived_never_trust_flag")

        g02_id = comm_resource_ids.get("G02_RESTORED")
        g07_id = comm_resource_ids.get("G07_RESTORED")
        distinct_ids = bool(g02_id and g07_id and g02_id != g07_id)
        add_check("G02_G07_DISTINCT_RESOURCE_IDS", "G", True, distinct_ids, source="matched_restoration.G02_RESTORED/G07_RESTORED.restored_resource_id", rule="no_cross_sku_substitution")

        ro3 = mr.get("G03_G04_RESTORED")
        if not isinstance(ro3, dict):
            add_check("G03_G04_RESTORED_PRESENT", "G", True, False, source="cases.G.matched_restoration.G03_G04_RESTORED", rule="mandatory_evidence_required")
        else:
            add_check("G03_G04_RESTORED_PRESENT", "G", True, True, source="cases.G.matched_restoration.G03_G04_RESTORED", rule="mandatory_evidence_required")
            b3, a3 = ro3.get("before_sku"), ro3.get("after_sku")
            wv3, sc3_id = ro3.get("world_version"), ro3.get("scenario_id")
            add_check("G03_G04_RESTORED_BEFORE_SKU", "G", "G03", b3 if isinstance(b3, str) and b3 else None, source="matched_restoration.G03_G04_RESTORED.before_sku")
            add_check("G03_G04_RESTORED_AFTER_SKU", "G", "G03", a3 if isinstance(a3, str) and a3 else None, source="matched_restoration.G03_G04_RESTORED.after_sku")
            add_check("G03_G04_RESTORED_WORLD", "G", True, _is_nonempty_id(wv3), source="matched_restoration.G03_G04_RESTORED.world_version")
            add_check("G03_G04_RESTORED_SCENARIO", "G", True, _is_nonempty_id(sc3_id), source="matched_restoration.G03_G04_RESTORED.scenario_id")
            sc3 = ro3.get("stock_complete_g03_before")
            sc4 = ro3.get("stock_complete_g04_before")
            sca = ro3.get("stock_complete_after")
            add_check("G03_G04_G03_INCOMPLETE_BEFORE", "G", False, sc3 if type(sc3) is bool else None, source="matched_restoration.G03_G04_RESTORED.stock_complete_g03_before")
            add_check("G03_G04_G04_INCOMPLETE_BEFORE", "G", False, sc4 if type(sc4) is bool else None, source="matched_restoration.G03_G04_RESTORED.stock_complete_g04_before")
            add_check("G03_G04_COMPLETE_AFTER", "G", True, sca if type(sca) is bool else None, source="matched_restoration.G03_G04_RESTORED.stock_complete_after")
            # Authoritative per-store inventory reconciliation (150 + 150 = 300)
            exp_inv_rows = {"S-MR1": 150, "S-MR2": 150}
            inv_rows = ro3.get("inventory_rows_by_store")
            inv_rows_ok = (
                isinstance(inv_rows, dict)
                and set(inv_rows.keys()) == set(exp_inv_rows.keys())
                and all(type(inv_rows[k]) is int and inv_rows[k] == exp_inv_rows[k] for k in exp_inv_rows)
            )
            add_check("G03_G04_INVENTORY_ROWS_EXACT", "G", exp_inv_rows, inv_rows if isinstance(inv_rows, dict) else "__MISSING__", source="matched_restoration.G03_G04_RESTORED.inventory_rows_by_store")
            ev_stk = ro3.get("evidence_loader_stock_units")
            add_check("G03_G04_EVIDENCE_LOADER_STOCK_EXACT", "G", 300, ev_stk if type(ev_stk) is int else "__MISSING__", source="matched_restoration.G03_G04_RESTORED.evidence_loader_stock_units")
            stk_u = ro3.get("after_available_stock_units")
            add_check("G03_G04_STOCK_EXACT_300", "G", 300, stk_u if type(stk_u) is int else "__MISSING__", source="matched_restoration.G03_G04_RESTORED.after_available_stock_units")
            res3_id = ro3.get("restored_resource_id")
            add_check("G03_G04_RESOURCE_ID", "G", True, _is_nonempty_id(res3_id), source="matched_restoration.G03_G04_RESTORED.restored_resource_id")
            pa = ro3.get("promo_action")
            add_check("G03_G04_PROMO_ACTION_EXACT", "G", "ESCALATE_REVIEW", pa, source="matched_restoration.G03_G04_RESTORED.promo_action")
            # Authoritative SQL readback reconciliation against persisted promotion.recommendation
            rb3 = ro3.get("sql_readback")
            rb3_ok = isinstance(rb3, dict)
            add_check("G03_G04_SQL_READBACK_PRESENT", "G", True, rb3_ok, source="matched_restoration.G03_G04_RESTORED.sql_readback", rule="mandatory_evidence_required")
            add_check("G03_G04_SQL_REC_ID_MATCH", "G", res3_id if _is_nonempty_id(res3_id) else "__MISSING__", rb3.get("recommendation_id") if rb3_ok else "__MISSING__", source="matched_restoration.G03_G04_RESTORED.sql_readback.recommendation_id")
            add_check("G03_G04_SQL_SKU_MATCH", "G", "G03", rb3.get("sku") if rb3_ok else "__MISSING__", source="matched_restoration.G03_G04_RESTORED.sql_readback.sku")
            add_check("G03_G04_SQL_WORLD_MATCH", "G", wv3 if _is_nonempty_id(wv3) else "__MISSING__", rb3.get("world_version") if rb3_ok else "__MISSING__", source="matched_restoration.G03_G04_RESTORED.sql_readback.world_version")
            add_check("G03_G04_SQL_SCENARIO_MATCH", "G", sc3_id if _is_nonempty_id(sc3_id) else "__MISSING__", rb3.get("scenario_id") if rb3_ok else "__MISSING__", source="matched_restoration.G03_G04_RESTORED.sql_readback.scenario_id")
            add_check("G03_G04_SQL_ACTION_MATCH", "G", "ESCALATE_REVIEW", rb3.get("action") if rb3_ok else "__MISSING__", source="matched_restoration.G03_G04_RESTORED.sql_readback.action")
            add_check("G03_G04_SQL_STOCK_MATCH", "G", 300, rb3.get("available_stock_units") if (rb3_ok and type(rb3.get("available_stock_units")) is int) else "__MISSING__", source="matched_restoration.G03_G04_RESTORED.sql_readback.available_stock_units")
            # State delta reconciliation: exactly 1 promo rec, 1 reservation, 0 unrelated side effects
            sd3 = ro3.get("state_delta")
            expected_sd3 = {
                "promo_recs": 1, "reservations": 1,
                "actionable_comm_recs": 0, "decisions": 0,
                "commitments": 0, "outbox_events": 0, "receipts": 0,
            }
            sd3_ok = isinstance(sd3, dict)
            add_check("G03_G04_STATE_DELTA_PRESENT", "G", True, sd3_ok, source="matched_restoration.G03_G04_RESTORED.state_delta", rule="mandatory_evidence_required")
            for fld3, exp_v3 in expected_sd3.items():
                obs_v3 = sd3.get(fld3) if sd3_ok else None
                add_check(f"G03_G04_DELTA_{fld3.upper()}", "G", exp_v3, obs_v3 if type(obs_v3) is int else "__MISSING__", source=f"matched_restoration.G03_G04_RESTORED.state_delta.{fld3}")
            rb3_all = rb3_ok and (
                _is_nonempty_id(res3_id) and rb3.get("recommendation_id") == res3_id
                and rb3.get("sku") == "G03"
                and _is_nonempty_id(wv3) and rb3.get("world_version") == wv3
                and _is_nonempty_id(sc3_id) and rb3.get("scenario_id") == sc3_id
                and rb3.get("action") == "ESCALATE_REVIEW"
                and type(rb3.get("available_stock_units")) is int and rb3.get("available_stock_units") == 300
            )
            sd3_all = sd3_ok and all(type(sd3.get(k)) is int and sd3.get(k) == v for k, v in expected_sd3.items())
            derived_g03 = (
                b3 == "G03" and a3 == "G03"
                and sc3 is False and sc4 is False and sca is True
                and inv_rows_ok and type(ev_stk) is int and ev_stk == 300 and type(stk_u) is int and stk_u == 300
                and _is_nonempty_id(res3_id) and pa == "ESCALATE_REVIEW"
                and rb3_all and sd3_all
            )
            add_check("G03_G04_DERIVED_RECOVERED", "G", True, derived_g03, source="matched_restoration.G03_G04_RESTORED", rule="independently_derived_never_trust_flag")

    # 7. Counterfactual single-variable isolation
    cf = bundle["counterfactuals"]
    add_check("CF_B1_SINGLE_VAR", "B", True, bool(cf["B1_STOCK_ONLY"]["single_variable_isolated"]) and bool(cf["B1_STOCK_ONLY"]["outcome_reversed"]), source="layer_a_diff")
    add_check("CF_B2_SINGLE_VAR", "B", True, bool(cf["B2_RESERVATION_ONLY"]["single_variable_isolated"]) and bool(cf["B2_RESERVATION_ONLY"]["outcome_reversed"]), source="layer_a_diff")
    add_check("CF_E_SINGLE_VAR", "E", True, bool(cf["E_FUNDING_ONLY"]["single_variable_isolated"]) and bool(cf["E_FUNDING_ONLY"]["outcome_reversed"]), source="layer_a_diff")
    add_check("CF_FC_SHIFT", "D", True, bool(cf["forecast_shift_sensitivity"]["changed_hold_contrib"]), source="forecast_shift")

    # 8. R3-D04: MANDATORY COMPLETE BROWSER EVIDENCE (cannot be skipped in full acceptance!)
    browser_mode = "BACKEND_ONLY_DIAGNOSTIC" if backend_only_diagnostic else "FULL_ACCEPTANCE"
    if not backend_only_diagnostic:
        br = bundle.get("browser_verification")
        if not isinstance(br, dict):
            add_check("BROWSER_VERIFICATION_PRESENT", "GLOBAL", True, False, source="browser_verification", rule="mandatory_in_full_acceptance")
        else:
            add_check("BROWSER_VERIFICATION_PRESENT", "GLOBAL", True, True, source="browser_verification", rule="mandatory_in_full_acceptance")
            add_check("BROWSER_SAME_DB", "GLOBAL", True, bool(br.get("same_db_as_financial_acceptance")), source="browser_verification.same_db_as_financial_acceptance")
            add_check("BROWSER_WORLD_MATCH", "GLOBAL", live_wv, br.get("world_version"), source="browser_verification.world_version")

            raw_cases = br.get("cases")
            if not isinstance(raw_cases, list):
                add_check("BROWSER_CASE_SET_EXACT", "GLOBAL", sorted(REQUIRED_BROWSER_CASES), None, source="browser_verification.cases")
            else:
                seen_ids = [r.get("case_id") for r in raw_cases]
                dups = sorted({x for x in seen_ids if seen_ids.count(x) > 1})
                unknown = sorted({str(x) for x in seen_ids if x not in REQUIRED_BROWSER_CASES})
                missing = sorted(set(REQUIRED_BROWSER_CASES) - set(seen_ids))
                add_check("BROWSER_CASE_SET_EXACT", "GLOBAL", {"missing": [], "duplicates": [], "unknown": []}, {"missing": missing, "duplicates": dups, "unknown": unknown}, source="browser_verification.cases")

                by_cid = {r["case_id"]: r for r in raw_cases if isinstance(r, dict) and "case_id" in r}
                expected_meta = {
                    "A": (cases["A"]["layer_c_observed"]["recommendation_id"], cases["A"]["layer_c_observed"]["sku"], cases["A"]["layer_c_observed"]["selected_action"], "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED", cases["A"]["layer_c_observed"]["status"], "comm", cases["A"]["layer_c_observed"]["alternatives"]),
                    "B1": (cases["B1"]["layer_c_observed"]["recommendation_id"], cases["B1"]["layer_c_observed"]["sku"], cases["B1"]["layer_c_observed"]["selected_action"], "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED", cases["B1"]["layer_c_observed"]["status"], "comm", cases["B1"]["layer_c_observed"]["alternatives"]),
                    "C": (cases["C"]["layer_c_observed"]["recommendation_id"], cases["C"]["layer_c_observed"]["sku"], cases["C"]["layer_c_observed"]["selected_action"], "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED", cases["C"]["layer_c_observed"]["status"], "comm", cases["C"]["layer_c_observed"]["alternatives"]),
                    "D_PROMO": (cases["D"]["layer_c_observed"]["promotion"]["recommendation_id"], cases["D"]["layer_c_observed"]["promotion"]["sku"], cases["D"]["layer_c_observed"]["promotion"]["action"], "DISABLED_NO_PROMOTION_EXECUTED", cases["D"]["layer_c_observed"]["promotion"]["status"], "promo", cases["D"]["layer_c_observed"]["promotion"]),
                    "D_COMM": (cases["D"]["layer_c_observed"]["commercial"]["recommendation_id"], cases["D"]["layer_c_observed"]["commercial"]["sku"], cases["D"]["layer_c_observed"]["commercial"]["selected_action"], "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED", cases["D"]["layer_c_observed"]["commercial"]["status"], "comm", cases["D"]["layer_c_observed"]["commercial"]["alternatives"]),
                    "F": (cases["F"]["layer_c_observed"]["recommendation_id"], cases["F"]["layer_c_observed"]["sku"], cases["F"]["layer_c_observed"]["selected_action"], "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED", cases["F"]["layer_c_observed"]["status"], "comm", cases["F"]["layer_c_observed"]["alternatives"]),
                    "H_V1": (cases["H"]["historical_v1"]["recommendation_id"], cases["H"]["historical_v1"]["sku"], cases["H"]["historical_v1"]["action"], "DISABLED_NO_PROMOTION_EXECUTED", cases["H"]["historical_v1"]["status"], "promo", cases["H"]["historical_v1"]),
                    "H_V2": (cases["H"]["revised_v2"]["recommendation_id"], cases["H"]["revised_v2"]["sku"], cases["H"]["revised_v2"]["action"], "DISABLED_NO_PROMOTION_EXECUTED", cases["H"]["revised_v2"]["status"], "promo", cases["H"]["revised_v2"]),
                }
                for cid, (exp_id, exp_sku, exp_act, exp_exec, exp_st, kind, exp_fin) in expected_meta.items():
                    row = by_cid.get(cid, {})
                    add_check(f"BROWSER_ID_{cid}", cid, exp_id, row.get("rec_id"), source="browser_network_and_dom")
                    add_check(f"BROWSER_API_REC_ID_{cid}", cid, exp_id, row.get("api_response_rec_id"), source="browser_api_json_body", rule="mandatory_evidence_required")
                    if kind == "promo":
                        add_check(f"BROWSER_DETAIL_ID_{cid}", cid, exp_id, row.get("observed_detail_rec_id"), source="browser_dom_detail_panel", rule="mandatory_evidence_required")
                    add_check(f"BROWSER_SKU_{cid}", cid, exp_sku, row.get("sku"), source="browser_dom")
                    add_check(f"BROWSER_WORLD_{cid}", cid, live_wv, row.get("world_version"), source="browser_metadata")
                    add_check(f"BROWSER_FETCHED_{cid}", cid, True, bool(row.get("api_fetched_exact_id")), source="browser_network")
                    add_check(f"BROWSER_ACTION_{cid}", cid, exp_act, row.get("observed_action"), source="browser_dom")
                    add_check(f"BROWSER_EXEC_{cid}", cid, exp_exec, row.get("observed_execution_status"), source="browser_dom")
                    add_check(f"BROWSER_STATUS_{cid}", cid, exp_st, row.get("observed_status"), source="browser_dom")
                    obs_fin = row.get("observed_financials")
                    if not isinstance(obs_fin, dict) or not obs_fin:
                        add_check(f"BROWSER_FIN_PRESENT_{cid}", cid, True, False, source="browser_dom.observed_financials")
                        continue
                    add_check(f"BROWSER_FIN_PRESENT_{cid}", cid, True, True, source="browser_dom.observed_financials")
                    if kind == "promo":
                        for fkey in ("regular_price", "promo_price", "net_contribution", "delta_vs_baseline", "fixed_cost", "funding_applied"):
                            add_check(f"BROWSER_FIN_{cid}_{fkey}", cid, True, _money_eq(exp_fin[fkey], obs_fin.get(fkey)), source=f"browser_dom.promo.{fkey}")
                        add_check(f"BROWSER_FIN_{cid}_fulfilled_units", cid, str(exp_fin["fulfilled_units"]), str(obs_fin.get("fulfilled_units", "")).strip(), source="browser_dom.promo.fulfilled_units")
                        add_check(f"BROWSER_FIN_{cid}_break_even_units", cid, str(exp_fin["break_even_units"]), str(obs_fin.get("break_even_units", "")).strip(), source="browser_dom.promo.break_even_units")
                    else:
                        hold_obs = obs_fin.get("HOLD_CURRENT_PRICE_contribution")
                        add_check(f"BROWSER_FIN_{cid}_HOLD_contrib", cid, True, _money_eq(exp_fin["HOLD_CURRENT_PRICE"]["contrib"], hold_obs), source="browser_dom.alt.HOLD_CURRENT_PRICE.contribution")
                        if "MATCH_COMPETITOR" in exp_fin and cid != "D_COMM":
                            add_check(f"BROWSER_FIN_{cid}_MATCH_contrib", cid, True, _money_eq(exp_fin["MATCH_COMPETITOR"]["contrib"], obs_fin.get("MATCH_COMPETITOR_contribution")), source="browser_dom.alt.MATCH_COMPETITOR.contribution")
                        if "HOLD_WITH_TRANSFER" in exp_fin:
                            add_check(f"BROWSER_FIN_{cid}_HOLD_TX_contrib", cid, True, _money_eq(exp_fin["HOLD_WITH_TRANSFER"]["contrib"], obs_fin.get("HOLD_WITH_TRANSFER_contribution")), source="browser_dom.alt.HOLD_WITH_TRANSFER.contribution")
                        if "PROMOTE" in exp_fin:
                            add_check(f"BROWSER_FIN_{cid}_PROMOTE_contrib", cid, True, _money_eq(exp_fin["PROMOTE"]["contrib"], obs_fin.get("PROMOTE_contribution")), source="browser_dom.alt.PROMOTE.contribution")

    failed = [c for c in checks if not c["passed"]]
    checks_ok = (
        len(failed) == 0
        and mandatory_total == mandatory_evaluated
        and missing_mandatory == 0
        and unknown_mandatory == 0
        and failed_mandatory == 0
    )
    # Diagnostic backend-only mode MUST NEVER emit full acceptance PASS!
    all_ok = checks_ok and (not backend_only_diagnostic)
    return {
        "phase": "UC4 Phase 5.1-R3C-R3",
        "evaluation_mode": browser_mode,
        "contract_id": contract["contract_id"],
        "contract_version": contract["version"],
        "contract_sha256": contract["contract_sha256"],
        "mandatory_fields_total": mandatory_total,
        "mandatory_fields_evaluated": mandatory_evaluated,
        "missing_mandatory_fields": missing_mandatory,
        "unknown_mandatory_fields": unknown_mandatory,
        "failed_mandatory_fields": failed_mandatory,
        "total_checks": len(checks),
        "passed_checks": len(checks) - len(failed),
        "failed_checks": failed,
        "checks_passed_in_mode": checks_ok,
        "all_passed": all_ok,
        "contract_coverage": coverage_rows,
        "independent_recomputation": recomp_rows,
        "checks": checks,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bundle", required=True)
    ap.add_argument("--contract", required=True)
    ap.add_argument("--output", default="")
    ap.add_argument("--backend-only-diagnostic", action="store_true", help="Diagnostic only; CANNOT produce full acceptance PASS.")
    args = ap.parse_args()

    try:
        contract = load_and_validate_contract_v3(Path(args.contract))
    except ContractValidationError as exc:
        err = {"all_passed": False, "error_code": exc.code, "message": str(exc)}
        if args.output:
            Path(args.output).write_text(json.dumps(err, indent=2), encoding="utf-8")
        print(json.dumps(err))
        return 2

    bundle = json.loads(Path(args.bundle).read_text(encoding="utf-8-sig"))
    report = evaluate_bundle(bundle, contract, backend_only_diagnostic=args.backend_only_diagnostic)
    if args.output:
        Path(args.output).write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps({
        "all_passed": report["all_passed"],
        "evaluation_mode": report["evaluation_mode"],
        "mandatory_fields_total": report["mandatory_fields_total"],
        "mandatory_fields_evaluated": report["mandatory_fields_evaluated"],
        "failed_checks": [c["check_id"] for c in report["failed_checks"]],
    }))
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
