"""LangGraph orchestration for the Commercial Decision Agent (Phase 3-R7, TCS FR-4.06).

Rules:
- Never imports other agents or `mockworld`.
- All math comes from `engines/commercial_decision.py`.
- Policy values are loaded directly from `policy/commercial_decision.v1.json`.
- Evaluates the non-duplicated 4-option decision set:
  1. `HOLD_CURRENT_PRICE` (baseline, no transfer)
  2. `HOLD_WITH_TRANSFER` (unchanged price + validated transfer, evaluated on HOLD demand)
  3. `MATCH_COMPETITOR` (candidate price, no transfer; omitted when identical to HOLD)
  4. `MATCH_WITH_TRANSFER` (candidate price + validated transfer; omitted when identical to HOLD_WITH_TRANSFER)
- Fails closed on explicit zero/negative/mismatched transfer qty, inverted/negative/nonfinite
  cost bounds, missing network stock, incomplete national demand, or missing multi-store split.
- Never executes prices, stock transfers, or POs (`DISABLED_NO_COMMERCIAL_ACTION_EXECUTED`).
"""
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

from langgraph.graph import END, StateGraph

from agents.commercial.state import CommercialAgentState
from contracts.commercial_decisions import (
    CommercialActionType,
    CommercialAlternative,
    CommercialRecStatus,
    CommercialRecommendation,
    EVIDENCE_SNAPSHOT_SCHEMA_V2,
)
from contracts.forecasting import FinancialStatus, RiskClassification
from engines.commercial_decision import (
    COMMERCIAL_ENGINE_VERSION,
    compute_comm_fp,
    compute_network_fulfillment,
    evaluate_commercial_alternative,
    select_commercial_action,
)
from engines.commercial_provenance import build_agent_contributions_v2
from policy import load_policy_snapshot

AGENT_VERSION = "comm-agent@1.2.0"
POLICY_NAME = "commercial_decision.v1"
POLICY_VERSION = "commercial_decision@1.0.0"


def _evaluate_scenarios_node(state: CommercialAgentState) -> CommercialAgentState:
    pol_snap = load_policy_snapshot(POLICY_NAME)
    min_gm_pct = Decimal(str(pol_snap.data["min_gross_margin_pct"]))

    cur_p = state["current_price"]
    match_p = state["match_price"]
    # Use projected commodity-adjusted unit cost consistently across ALL alternatives
    proj_cost = state.get("projected_unit_cost")
    cost = proj_cost if proj_cost is not None else state["unit_cost"]
    for field in ("hold_demand", "match_demand", "available_inventory", "transfer_qty"):
        value = state.get(field)
        if value is not None and type(value) is not int:
            raise ValueError(f"NON_INTEGER_UNITS: {field}")
    for field in ("location_demand", "match_location_demand"):
        if any(type(value) is not int for value in (state.get(field) or {}).values()):
            raise ValueError(f"NON_INTEGER_UNITS: {field}")
    if any(type(q) is not int or type(early) is not bool
           for _, _, q, early in (state.get("transfer_lines") or ())):
        raise ValueError("INVALID_TRANSFER_LINE_TYPE")
    hold_dem = int(state["hold_demand"])
    match_dem = int(state["match_demand"])
    avail = int(state["available_inventory"])
    t_qty = state.get("transfer_qty")
    t_lo = state.get("transfer_cost_low")
    t_hi = state.get("transfer_cost_high")
    halo_unit = state.get("kvi_halo_margin_per_extra_unit", Decimal("0.00"))

    loc_stock = state.get("location_stock")
    loc_demand = state.get("location_demand")
    explicit_match_loc_demand = state.get("match_location_demand")
    tx_lines = state.get("transfer_lines")
    incoming_issues = tuple(state.get("evidence_issues") or ())
    missing_periods = state.get("forecast_missing_periods") or {}

    # Detect incomplete national demand (missing store or partial period coverage)
    incomplete_national = (
        state.get("location_scope", "NATIONAL") == "NATIONAL"
        and (
            any(
                r.startswith(("MISSING_DEMAND_STORE:", "PARTIAL_TRAILING_HISTORY:", "DUPLICATE_FORECAST_TARGET_DATE:"))
                for r in incoming_issues
            )
            or any(int(v) > 0 for v in missing_periods.values())
        )
    )

    hold_net = None
    match_net = None
    hold_tx_net = None
    match_tx_net = None
    match_blocked_reason: str | None = None
    transfer_blocked_reason: str | None = None

    # Validate cost interval bounds strictly (never construct inverted/negative/nonfinite intervals)
    cost_interval_invalid = False
    for cv in (t_lo, t_hi):
        if cv is not None and (not cv.is_finite() or cv < Decimal("0")):
            cost_interval_invalid = True
    if t_lo is not None and t_hi is not None and not cost_interval_invalid and t_lo > t_hi:
        cost_interval_invalid = True

    if loc_stock is not None and loc_demand is not None:
        loc_demand_int = {str(k): int(v) for k, v in loc_demand.items()}
        loc_demand_sum = sum(loc_demand_int.values())
        if hold_dem != loc_demand_sum:
            raise ValueError(
                f"CONTRADICTORY_HOLD_DEMAND: hold_demand={hold_dem} != sum(location_demand)={loc_demand_sum}"
            )
        hold_net = compute_network_fulfillment(
            location_stock=loc_stock, location_demand=loc_demand_int, transfers=[],
        )
        hold_fulfilled = int(hold_net["total_fulfilled"])
        hold_avail_for_eval = hold_fulfilled

        # Resolve explicit location-specific demand map for MATCH alternative
        if explicit_match_loc_demand is not None:
            match_loc_demand: dict[str, int] | None = {
                str(k): int(v) for k, v in explicit_match_loc_demand.items()
            }
            if set(match_loc_demand) != set(loc_demand_int):
                raise ValueError("MISMATCHED_DEMAND_LOCATION_SCOPE")
            match_loc_sum = sum(match_loc_demand.values())
            if match_dem != match_loc_sum:
                raise ValueError(
                    f"CONTRADICTORY_MATCH_DEMAND: match_demand={match_dem} != sum(match_location_demand)={match_loc_sum}"
                )
        elif len(loc_demand_int) == 1:
            sole_loc = next(iter(loc_demand_int))
            match_loc_demand = {sole_loc: match_dem}
        elif match_dem == loc_demand_sum:
            # Constant-demand diagnostic: per-store demand unchanged
            match_loc_demand = dict(loc_demand_int)
        else:
            match_loc_demand = None
            match_blocked_reason = "MISSING_MATCH_LOCATION_DEMAND_SPLIT"

        if match_loc_demand is not None:
            match_net = compute_network_fulfillment(
                location_stock=loc_stock, location_demand=match_loc_demand, transfers=[],
            )
            match_avail_for_eval = int(match_net["total_fulfilled"])
        else:
            match_avail_for_eval = 0
    else:
        loc_demand_int = None
        hold_fulfilled = min(hold_dem, avail)
        hold_avail_for_eval = avail
        match_loc_demand = None
        match_avail_for_eval = avail

    # Calculate HOLD once with the exact fulfillment used in its displayed outcome
    hold_contrib = (cur_p - cost) * hold_fulfilled
    hold_alt = evaluate_commercial_alternative(
        action_type=CommercialActionType.HOLD_CURRENT_PRICE,
        price=cur_p, unit_cost=cost, expected_demand_units=hold_dem,
        available_inventory_units=hold_avail_for_eval, hold_product_contribution=hold_contrib,
        min_gross_margin_pct=min_gm_pct,
    )
    hold_contrib_cmp = hold_alt.expected_product_contribution
    alts: list[CommercialAlternative] = [hold_alt]

    # Distinct match option only when price or demand actually differs from HOLD
    has_distinct_match = (match_p != cur_p) or (match_dem != hold_dem) or (
        explicit_match_loc_demand is not None
        and loc_demand_int is not None
        and explicit_match_loc_demand != loc_demand_int
    )

    if loc_stock is not None and loc_demand is not None and set(loc_demand) - set(loc_stock):
        incoming_issues += ("MISSING_STORE_STOCK",)
        incomplete_national = True
    if incomplete_national:
        match_blocked_reason = "INCOMPLETE_NATIONAL_DEMAND_BLOCKED"

    # Evaluate transfer-plan validity strictly (distinguish omitted transfer_qty=None from explicit 0!)
    has_transfer_proposal = bool(tx_lines) or (t_qty is not None and t_qty != 0) or cost_interval_invalid
    if tx_lines:
        if any(int(q) <= 0 for _, _, q, _ in tx_lines) or any(str(s) == str(d) for s, d, _, _ in tx_lines):
            transfer_blocked_reason = "INVALID_TRANSFER_LINE_QTY"
        else:
            tx_line_sum = sum(int(q) for _, _, q, _ in tx_lines)
            if t_qty is not None and int(t_qty) < 0:
                transfer_blocked_reason = "INVALID_TRANSFER_QTY"
            elif t_qty is not None and int(t_qty) != tx_line_sum:
                transfer_blocked_reason = "CONTRADICTORY_TRANSFER_PLAN_QTY"
            elif cost_interval_invalid:
                transfer_blocked_reason = "INVALID_TRANSFER_COST_INTERVAL"
            elif incomplete_national:
                transfer_blocked_reason = "INCOMPLETE_NATIONAL_DEMAND_BLOCKED"
            elif loc_stock is None or loc_demand_int is None:
                transfer_blocked_reason = "MISSING_NETWORK_EVIDENCE_FOR_TRANSFER"
    elif t_qty is not None and int(t_qty) < 0:
        transfer_blocked_reason = "INVALID_TRANSFER_QTY"
    elif t_qty is not None and int(t_qty) > 0:
        transfer_blocked_reason = "UNGROUNDED_TRANSFER_QUANTITY_BLOCKED"
    elif cost_interval_invalid:
        transfer_blocked_reason = "INVALID_TRANSFER_COST_INTERVAL"

    safe_t_lo = None if cost_interval_invalid else t_lo
    safe_t_hi = None if cost_interval_invalid else t_hi

    # Option 2: HOLD_WITH_TRANSFER (keep current price, move stock, evaluated on HOLD demand!)
    if has_transfer_proposal:
        if transfer_blocked_reason is not None:
            alts.append(CommercialAlternative(
                action_type=CommercialActionType.HOLD_WITH_TRANSFER,
                price=cur_p, unit_cost=cost,
                expected_demand_units=hold_dem,
                available_inventory_units=0,
                expected_fulfilled_units=0,
                expected_lost_units=hold_dem,
                expected_revenue=Decimal("0.00"),
                expected_product_contribution=Decimal("0.00"),
                incremental_contribution_vs_hold=Decimal("0.00") - hold_contrib_cmp,
                incremental_halo_margin=Decimal("0.00"),
                transfer_cost_low=safe_t_lo,
                transfer_cost_high=safe_t_hi,
                net_incremental_impact_low=None,
                net_incremental_impact_high=None,
                stock_feasible=False,
                admissible=False,
                financial_status=FinancialStatus.INSUFFICIENT_FINANCIAL_EVIDENCE,
                reason_codes=(transfer_blocked_reason, "INVENTORY_INTERVENTION_SAME_PRICE"),
            ))
        else:
            hold_tx_net = compute_network_fulfillment(
                location_stock=loc_stock, location_demand=loc_demand_int, transfers=tx_lines,
            )
            hold_tx_avail = int(hold_tx_net["total_fulfilled"])
            extra_units_ht = max(0, min(hold_dem, hold_tx_avail) - hold_fulfilled)
            hold_t_alt = evaluate_commercial_alternative(
                action_type=CommercialActionType.HOLD_WITH_TRANSFER,
                price=cur_p, unit_cost=cost, expected_demand_units=hold_dem,
                available_inventory_units=hold_tx_avail, hold_product_contribution=hold_contrib_cmp,
                incremental_halo_margin=halo_unit * extra_units_ht,
                transfer_cost_low=safe_t_lo, transfer_cost_high=safe_t_hi,
                min_gross_margin_pct=min_gm_pct,
                requires_transfer_cost=True,
            )
            hold_t_alt = hold_t_alt.model_copy(update={
                "reason_codes": tuple(list(hold_t_alt.reason_codes) + ["INVENTORY_INTERVENTION_SAME_PRICE"]),
            })
            alts.append(hold_t_alt)

    # Option 3: MATCH_COMPETITOR (only when price/demand differs from HOLD — prevents duplicate options!)
    if has_distinct_match:
        if match_blocked_reason is not None:
            alts.append(CommercialAlternative(
                action_type=CommercialActionType.MATCH_COMPETITOR,
                price=match_p, unit_cost=cost,
                expected_demand_units=match_dem,
                available_inventory_units=0,
                expected_fulfilled_units=0,
                expected_lost_units=match_dem,
                expected_revenue=Decimal("0.00"),
                expected_product_contribution=Decimal("0.00"),
                incremental_contribution_vs_hold=Decimal("0.00") - hold_contrib_cmp,
                incremental_halo_margin=Decimal("0.00"),
                transfer_cost_low=Decimal("0.00"),
                transfer_cost_high=Decimal("0.00"),
                net_incremental_impact_low=None,
                net_incremental_impact_high=None,
                stock_feasible=False,
                admissible=False,
                financial_status=FinancialStatus.INSUFFICIENT_FINANCIAL_EVIDENCE,
                reason_codes=(match_blocked_reason,),
            ))
        else:
            extra_units_match = max(0, min(match_dem, match_avail_for_eval) - hold_fulfilled)
            alts.append(evaluate_commercial_alternative(
                action_type=CommercialActionType.MATCH_COMPETITOR,
                price=match_p, unit_cost=cost, expected_demand_units=match_dem,
                available_inventory_units=match_avail_for_eval, hold_product_contribution=hold_contrib_cmp,
                incremental_halo_margin=halo_unit * extra_units_match,
                min_gross_margin_pct=min_gm_pct,
            ))

    # Option 4: MATCH_WITH_TRANSFER (only when distinct from HOLD_WITH_TRANSFER and a transfer exists!)
    if has_distinct_match and has_transfer_proposal:
        m_tx_block = transfer_blocked_reason or (
            match_blocked_reason if (loc_stock is not None and match_loc_demand is None) else None
        )
        if m_tx_block is not None:
            alts.append(CommercialAlternative(
                action_type=CommercialActionType.MATCH_WITH_TRANSFER,
                price=match_p, unit_cost=cost,
                expected_demand_units=match_dem,
                available_inventory_units=0,
                expected_fulfilled_units=0,
                expected_lost_units=match_dem,
                expected_revenue=Decimal("0.00"),
                expected_product_contribution=Decimal("0.00"),
                incremental_contribution_vs_hold=Decimal("0.00") - hold_contrib_cmp,
                incremental_halo_margin=Decimal("0.00"),
                transfer_cost_low=safe_t_lo,
                transfer_cost_high=safe_t_hi,
                net_incremental_impact_low=None,
                net_incremental_impact_high=None,
                stock_feasible=False,
                admissible=False,
                financial_status=FinancialStatus.INSUFFICIENT_FINANCIAL_EVIDENCE,
                reason_codes=(m_tx_block,),
            ))
        else:
            match_tx_net = compute_network_fulfillment(
                location_stock=loc_stock, location_demand=match_loc_demand, transfers=tx_lines,
            )
            tx_avail = int(match_tx_net["total_fulfilled"])
            extra_units_t = max(0, min(match_dem, tx_avail) - hold_fulfilled)
            alts.append(evaluate_commercial_alternative(
                action_type=CommercialActionType.MATCH_WITH_TRANSFER,
                price=match_p, unit_cost=cost, expected_demand_units=match_dem,
                available_inventory_units=tx_avail, hold_product_contribution=hold_contrib_cmp,
                incremental_halo_margin=halo_unit * extra_units_t,
                transfer_cost_low=safe_t_lo, transfer_cost_high=safe_t_hi,
                min_gross_margin_pct=min_gm_pct,
                requires_transfer_cost=True,
            ))

    # Option 5: PROMOTE (only when scoped persisted promotion evidence is explicitly linked)
    promo_src = state.get("promotion_source")
    if isinstance(promo_src, dict):
        promo_action = str(promo_src.get("action") or "")
        promo_status = str(promo_src.get("source_status") or "")
        promo_currency = str(promo_src.get("currency") or "GBP")
        promo_blocked_reason: str | None = None
        if promo_status not in ("PENDING", "APPROVED"):
            promo_blocked_reason = f"PROMOTION_INELIGIBLE_STATUS:{promo_status}"
        elif promo_currency != "GBP":
            promo_blocked_reason = f"PROMOTION_UNSUPPORTED_CURRENCY:{promo_currency}"
        elif promo_action in ("VETO_MARGIN", "VETO_STOCK", "VETO_POLICY"):
            promo_blocked_reason = f"PROMOTION_UPSTREAM_{promo_action}"
        elif promo_action in ("PROPOSE_PROMOTION", "ESCALATE_REVIEW", "RETAIN_BASELINE"):
            raw_pp = promo_src.get("promo_price")
            raw_dem = promo_src.get("expected_demand_units")
            raw_stk = promo_src.get("available_stock_units")
            if raw_pp is None or raw_dem is None:
                promo_blocked_reason = "PROMOTION_MISSING_REQUIRED_ECONOMICS"
            else:
                pp = Decimal(str(raw_pp))
                p_dem = int(raw_dem)
                p_stk = min(int(raw_stk), avail) if raw_stk is not None else avail
                p_fixed = Decimal(str(promo_src.get("incremental_fixed_cost") or "0.00"))
                p_log = Decimal(str(promo_src.get("incremental_logistics_cost") or "0.00"))
                p_cannib = Decimal(str(promo_src.get("cannibalization_cost") or "0.00"))
                p_disp = Decimal(str(promo_src.get("post_event_displacement_cost") or "0.00"))
                p_halo = Decimal(str(promo_src.get("evidenced_halo_benefit") or "0.00"))
                # D03: Recompute verified supplier funding against CAPPED commercial fulfillment!
                capped_fulfilled = min(p_dem, max(0, p_stk))
                if promo_src.get("funding_per_unit") is not None and promo_src.get("funding_verified") is not None:
                    if bool(promo_src.get("funding_verified")) and str(promo_src.get("funding_currency") or promo_currency) == promo_currency:
                        f_pu = Decimal(str(promo_src["funding_per_unit"]))
                        raw_cap = promo_src.get("funding_cap")
                        f_cap = Decimal(str(raw_cap)) if raw_cap is not None else None
                        p_fund = f_pu * Decimal(capped_fulfilled)
                        if f_cap is not None:
                            p_fund = min(p_fund, f_cap)
                    else:
                        p_fund = Decimal("0.00")
                else:
                    orig_ful = promo_src.get("fulfilled_units")
                    orig_fund = Decimal(str(
                        promo_src.get("verified_funding_applied")
                        if promo_src.get("verified_funding_applied") is not None
                        else (promo_src.get("funding_applied") or "0.00")
                    ))
                    # Never carry precomputed funding across reduced fulfillment!
                    if orig_ful is not None and int(orig_ful) == capped_fulfilled:
                        p_fund = orig_fund
                    else:
                        p_fund = Decimal("0.00")
                extra_promo_costs = p_fixed + p_log + p_cannib + p_disp
                p_alt = evaluate_commercial_alternative(
                    action_type=CommercialActionType.PROMOTE,
                    price=pp,
                    unit_cost=cost,
                    expected_demand_units=p_dem,
                    available_inventory_units=max(0, p_stk),
                    hold_product_contribution=hold_contrib_cmp,
                    incremental_halo_margin=p_halo,
                    verified_funding=p_fund,
                    transfer_cost_low=Decimal("0.00"),
                    transfer_cost_high=Decimal("0.00"),
                    incremental_handling_cost=extra_promo_costs,
                    min_gross_margin_pct=min_gm_pct,
                )
                p_codes = list(p_alt.reason_codes)
                p_codes.append("PROMOTION_EVIDENCE_CONSUMED")
                is_admissible = p_alt.admissible
                if promo_action == "RETAIN_BASELINE":
                    # Diagnostic only: upstream RETAIN_BASELINE can never become an actionable PROMOTE!
                    is_admissible = False
                    p_codes.append("PROMOTION_UPSTREAM_RETAIN_BASELINE")
                if promo_src.get("requires_escalation"):
                    p_codes.append("PROMOTION_REQUIRES_ESCALATION")
                alts.append(p_alt.model_copy(update={"admissible": is_admissible, "reason_codes": tuple(p_codes)}))
        if promo_blocked_reason is not None:
            incoming_issues = incoming_issues + (promo_blocked_reason,)

    recon_summary = {
        "hold": {
            "total_physical_before_sales": hold_net["total_physical_before_sales"],
            "in_transit_qty": hold_net["in_transit_qty"],
            "total_fulfilled": hold_net["total_fulfilled"],
            "total_lost": hold_net["total_lost"],
        } if hold_net is not None else None,
        "hold_with_transfer": {
            "total_physical_before_sales": hold_tx_net["total_physical_before_sales"],
            "in_transit_qty": hold_tx_net["in_transit_qty"],
            "total_fulfilled": hold_tx_net["total_fulfilled"],
            "total_lost": hold_tx_net["total_lost"],
            "post_transfer_stock": hold_tx_net["post_transfer_stock"],
        } if hold_tx_net is not None else None,
        "match": {
            "total_physical_before_sales": match_net["total_physical_before_sales"],
            "in_transit_qty": match_net["in_transit_qty"],
            "total_fulfilled": match_net["total_fulfilled"],
            "total_lost": match_net["total_lost"],
        } if match_net is not None else None,
        "match_with_transfer": {
            "total_physical_before_sales": match_tx_net["total_physical_before_sales"],
            "in_transit_qty": match_tx_net["in_transit_qty"],
            "total_fulfilled": match_tx_net["total_fulfilled"],
            "total_lost": match_tx_net["total_lost"],
            "post_transfer_stock": match_tx_net["post_transfer_stock"],
        } if match_tx_net is not None else None,
    }
    extra_issues = list(incoming_issues)
    for code in (match_blocked_reason, transfer_blocked_reason):
        if code and code not in extra_issues:
            extra_issues.append(code)

    return {
        **state,
        "alternatives": alts,
        "evidence_issues": tuple(extra_issues),
        "reconciliation": recon_summary,
    }


def _select_and_build_node(state: CommercialAgentState) -> CommercialAgentState:
    pol_snap = load_policy_snapshot(POLICY_NAME)
    esc_gbp = Decimal(str(pol_snap.data["high_value_escalation_gbp"]))
    exp_days = int(pol_snap.data["recommendation_expiry_days"])
    pol_version = pol_snap.version

    alts = state["alternatives"]
    chosen, esc, codes = select_commercial_action(alts, high_value_escalation_gbp=esc_gbp)
    hold_alt = next(a for a in alts if a.action_type == CommercialActionType.HOLD_CURRENT_PRICE)

    # Full counterfactual reevaluation with zero halo!
    assumption_sensitive = False
    codes_list = list(codes)
    for iss in (state.get("evidence_issues") or ()):
        if iss not in codes_list:
            codes_list.append(iss)
    blocking_codes = {
        "UNGROUNDED_TRANSFER_QUANTITY_BLOCKED",
        "CONTRADICTORY_TRANSFER_PLAN_QTY",
        "INVALID_TRANSFER_QTY",
        "INVALID_TRANSFER_LINE_QTY",
        "INVALID_TRANSFER_COST_INTERVAL",
        "MISSING_NETWORK_EVIDENCE_FOR_TRANSFER",
        "MISSING_MATCH_LOCATION_DEMAND_SPLIT",
        "INCOMPLETE_NATIONAL_DEMAND_BLOCKED",
    }
    if any(r in blocking_codes for r in codes_list):
        esc = True
    promo_src = state.get("promotion_source")
    if (
        chosen.action_type == CommercialActionType.PROMOTE
        and isinstance(promo_src, dict)
        and promo_src.get("requires_escalation")
    ):
        esc = True
    if state.get("kvi_halo_margin_per_extra_unit", Decimal("0")) > Decimal("0"):
        cf_state = {**state, "kvi_halo_margin_per_extra_unit": Decimal("0.00")}
        cf_alts = _evaluate_scenarios_node(cf_state)["alternatives"]
        cf_chosen, _, _ = select_commercial_action(cf_alts, high_value_escalation_gbp=esc_gbp)
        if cf_chosen.action_type != chosen.action_type:
            assumption_sensitive = True
            if "HALO_ASSUMPTION_DECISION_REVERSAL" not in codes_list:
                codes_list.append("HALO_ASSUMPTION_DECISION_REVERSAL")
    codes = tuple(codes_list)

    rev_delta = chosen.expected_revenue - hold_alt.expected_revenue
    gm_delta = chosen.incremental_contribution_vs_hold
    risk_cls = (
        RiskClassification.HIGH
        if (esc or not chosen.stock_feasible)
        else (RiskClassification.MODERATE if assumption_sensitive else RiskClassification.LOW)
    )
    policy_digest = compute_comm_fp({
        "policy_version": pol_version,
        "policy_file_sha256": pol_snap.sha256,
        "calculation_version": COMMERCIAL_ENGINE_VERSION,
        "kvi_halo_margin_per_extra_unit": str(state.get("kvi_halo_margin_per_extra_unit", Decimal("0"))),
    })
    norm_tx_lines = (
        sorted([[str(s), str(d), int(q), bool(t)] for s, d, q, t in (state.get("transfer_lines") or [])])
        if state.get("transfer_lines") is not None
        else None
    )
    raw_t_qty = state.get("transfer_qty")
    evidence_snapshot = {
        "evidence_origin": state.get("evidence_origin") or "DIRECT_CALL",
        "world_version": state["world_version"],
        "scenario_id": state["scenario_id"],
        "sku": state["sku"],
        "location_scope": state.get("location_scope", "NATIONAL"),
        "origin_date": state["origin_date"].isoformat(),
        "demand_deadline": state["demand_deadline"].isoformat() if state.get("demand_deadline") else None,
        "current_price": str(state["current_price"]),
        "match_price": str(state["match_price"]),
        "unit_cost": str(state["unit_cost"]),
        "projected_unit_cost": str(state["projected_unit_cost"]) if state.get("projected_unit_cost") is not None else None,
        "hold_demand": int(state["hold_demand"]),
        "match_demand": int(state["match_demand"]),
        "available_inventory": int(state["available_inventory"]),
        "location_stock": state.get("location_stock"),
        "location_demand": state.get("location_demand"),
        "match_location_demand": state.get("match_location_demand"),
        "demand_basis": state.get("demand_basis"),
        "forecast_run_id": str(state["forecast_run_id"]) if state.get("forecast_run_id") else None,
        "forecast_source": state.get("forecast_source"),
        "forecast_fallback_stores": list(state.get("forecast_fallback_stores") or ()),
        "forecast_missing_periods": state.get("forecast_missing_periods"),
        "forecast_coverage_by_store": state.get("forecast_coverage_by_store"),
        "price_response_basis": state.get("price_response_basis") or "CONSTANT_DEMAND_NO_ELASTICITY_DIAGNOSTIC",
        "transfer_qty": int(raw_t_qty) if raw_t_qty is not None else None,
        "transfer_lines": norm_tx_lines,
        "transfer_evidence": state.get("transfer_evidence"),
        "tracked_eta_revisions": state.get("tracked_eta_revisions"),
        "transfer_cost_low": str(state["transfer_cost_low"]) if state.get("transfer_cost_low") is not None else None,
        "transfer_cost_high": str(state["transfer_cost_high"]) if state.get("transfer_cost_high") is not None else None,
        "reconciliation": state.get("reconciliation"),
        "competitive_ref_id": str(state["competitive_ref_id"]) if state.get("competitive_ref_id") else None,
        "inventory_ref_id": str(state["inventory_ref_id"]) if state.get("inventory_ref_id") else None,
        "commodity_ref_id": str(state["commodity_ref_id"]) if state.get("commodity_ref_id") else None,
        "policy_version": pol_version,
        "policy_file_sha256": pol_snap.sha256,
        "policy_digest": policy_digest,
        "evidence_issues": list(state.get("evidence_issues") or ()),
        "snapshot_schema_version": EVIDENCE_SNAPSHOT_SCHEMA_V2,
    }
    if state.get("promotion_ref_id") is not None or state.get("promotion_source") is not None:
        evidence_snapshot["promotion_ref_id"] = (
            str(state["promotion_ref_id"]) if state.get("promotion_ref_id") is not None else None
        )
        evidence_snapshot["promotion_source"] = state.get("promotion_source")
        if "PROMOTION_EVIDENCE_CONSUMED" not in codes_list:
            codes_list.append("PROMOTION_EVIDENCE_CONSUMED")
        if chosen.action_type == CommercialActionType.PROMOTE and "PROMOTION_ALTERNATIVE_SELECTED" not in codes_list:
            codes_list.append("PROMOTION_ALTERNATIVE_SELECTED")
        codes = tuple(codes_list)
    evidence_snapshot["agent_contributions"] = build_agent_contributions_v2(
        snapshot=evidence_snapshot,
        alternatives=alts,
        selected_action=chosen.action_type.value,
        reason_codes=codes,
        stock_feasible=chosen.stock_feasible,
        escalation_required=esc,
        competitive_source=state.get("competitive_source"),
        inventory_source=state.get("inventory_source"),
        commodity_source=state.get("commodity_source"),
        commodity_recommendation_source=state.get("commodity_recommendation_source"),
        promotion_source=state.get("promotion_source"),
    )

    ev_fp = compute_comm_fp(evidence_snapshot)
    chk = compute_comm_fp({"ev_fp": ev_fp, "action": chosen.action_type.value})

    label = (
        "HOLD_WITH_TRANSFER (inventory intervention, no price change)"
        if chosen.action_type == CommercialActionType.HOLD_WITH_TRANSFER
        else chosen.action_type.value
    )
    expl = (
        f"ESTIMATE: Recommended {label} for {state['sku']} "
        f"(rev_delta={rev_delta}, gm_delta={gm_delta}, net_low={chosen.net_incremental_impact_low}, "
        f"net_high={chosen.net_incremental_impact_high}, feasible={chosen.stock_feasible}, "
        f"financial={chosen.financial_status.value}, assumption_sensitive={assumption_sensitive})."
    )
    rec = CommercialRecommendation(
        recommendation_id=uuid4(),
        run_id=state["run_id"],
        world_version=state["world_version"],
        scenario_id=state["scenario_id"],
        sku=state["sku"],
        category=state["category"],
        location_scope=state.get("location_scope", "NATIONAL"),
        origin_date=state["origin_date"],
        selected_action=chosen.action_type,
        alternatives=tuple(alts),
        revenue_impact_vs_hold=rev_delta,
        gross_margin_impact_vs_hold=gm_delta,
        net_contribution_low=chosen.net_incremental_impact_low,
        net_contribution_high=chosen.net_incremental_impact_high,
        stock_feasible=chosen.stock_feasible,
        financial_status=chosen.financial_status,
        risk_classification=risk_cls,
        assumption_sensitive=assumption_sensitive,
        escalation_required=esc,
        status=CommercialRecStatus.PENDING,
        explanation=expl,
        competitive_ref_id=state.get("competitive_ref_id"),
        inventory_ref_id=state.get("inventory_ref_id"),
        commodity_ref_id=state.get("commodity_ref_id"),
        policy_version=pol_version,
        calculation_version=COMMERCIAL_ENGINE_VERSION,
        evidence_fingerprint=ev_fp,
        content_checksum=chk,
        expires_at=datetime.now(UTC) + timedelta(days=exp_days),
        reason_codes=codes,
        assumptions=(
            "ASSUMPTION: KVI halo & price-response are provisional synthetic assumptions (PA-01/PA-02); no causal elasticity is asserted.",
            "ASSUMPTION: Future Promotion and Customer Intent agents are NOT implemented.",
        ),
        evidence_snapshot=evidence_snapshot,
    )
    return {**state, "recommendation": rec, "status": "COMPLETED"}


def build_commercial_graph():
    g = StateGraph(CommercialAgentState)
    g.add_node("evaluate_scenarios", _evaluate_scenarios_node)
    g.add_node("select_and_build", _select_and_build_node)
    g.set_entry_point("evaluate_scenarios")
    g.add_edge("evaluate_scenarios", "select_and_build")
    g.add_edge("select_and_build", END)
    return g.compile()


class CommercialInputError(ValueError):
    """Raised when required direct inputs to run_commercial_agent are missing or invalid."""


def _validate_positive_decimal(name: str, value: object) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite() or value <= Decimal("0"):
        raise CommercialInputError(
            f"INVALID_COMMERCIAL_INPUT:{name}: expected positive finite Decimal, got {value!r}"
        )
    return value


def run_commercial_agent(
    *,
    sku: str,
    category: str,
    world_version: str,
    origin_date: date,
    current_price: Decimal,
    match_price: Decimal,
    unit_cost: Decimal,
    hold_demand: int,
    match_demand: int,
    available_inventory: int,
    transfer_qty: int | None = None,
    transfer_cost_low: Decimal | None = None,
    transfer_cost_high: Decimal | None = None,
    kvi_halo_margin_per_extra_unit: Decimal = Decimal("0.00"),
    location_scope: str = "NATIONAL",
    scenario_id: str = "baseline",
    competitive_ref_id: UUID | None = None,
    inventory_ref_id: UUID | None = None,
    commodity_ref_id: UUID | None = None,
    projected_unit_cost: Decimal | None = None,
    forecast_source: str | None = None,
    forecast_run_id: UUID | None = None,
    location_stock: dict[str, int] | None = None,
    location_demand: dict[str, int] | None = None,
    match_location_demand: dict[str, int] | None = None,
    demand_basis: str | None = None,
    forecast_fallback_stores: tuple[str, ...] | None = None,
    forecast_missing_periods: dict[str, int] | None = None,
    forecast_coverage_by_store: dict[str, dict[str, object]] | None = None,
    price_response_basis: str | None = None,
    demand_deadline: date | None = None,
    transfer_lines: list[tuple[str, str, int, bool]] | None = None,
    transfer_evidence: list[dict[str, object]] | None = None,
    tracked_eta_revisions: dict[str, str] | None = None,
    evidence_issues: tuple[str, ...] | None = None,
    evidence_origin: str | None = None,
    competitive_source: dict[str, object] | None = None,
    inventory_source: dict[str, object] | None = None,
    commodity_source: dict[str, object] | None = None,
    commodity_recommendation_source: dict[str, object] | None = None,
    promotion_ref_id: UUID | None = None,
    promotion_source: dict[str, object] | None = None,
    run_id: UUID | None = None,
) -> CommercialAgentState:
    _validate_positive_decimal("current_price", current_price)
    _validate_positive_decimal("match_price", match_price)
    _validate_positive_decimal("unit_cost", unit_cost)
    if projected_unit_cost is not None:
        _validate_positive_decimal("projected_unit_cost", projected_unit_cost)
    app = build_commercial_graph()
    initial: CommercialAgentState = {
        "run_id": run_id or uuid4(),
        "world_version": world_version,
        "scenario_id": scenario_id,
        "origin_date": origin_date,
        "sku": sku,
        "category": category,
        "location_scope": location_scope,
        "current_price": current_price,
        "match_price": match_price,
        "unit_cost": unit_cost,
        "hold_demand": hold_demand,
        "match_demand": match_demand,
        "available_inventory": available_inventory,
        "transfer_qty": transfer_qty,
        "transfer_cost_low": transfer_cost_low,
        "transfer_cost_high": transfer_cost_high,
        "kvi_halo_margin_per_extra_unit": kvi_halo_margin_per_extra_unit,
        "competitive_ref_id": competitive_ref_id,
        "inventory_ref_id": inventory_ref_id,
        "commodity_ref_id": commodity_ref_id,
        "projected_unit_cost": projected_unit_cost,
        "forecast_source": forecast_source,
        "forecast_run_id": forecast_run_id,
        "location_stock": location_stock,
        "location_demand": location_demand,
        "match_location_demand": match_location_demand,
        "demand_basis": demand_basis,
        "forecast_fallback_stores": forecast_fallback_stores,
        "forecast_missing_periods": forecast_missing_periods,
        "forecast_coverage_by_store": forecast_coverage_by_store,
        "price_response_basis": price_response_basis,
        "demand_deadline": demand_deadline,
        "transfer_lines": transfer_lines,
        "transfer_evidence": transfer_evidence,
        "tracked_eta_revisions": tracked_eta_revisions,
        "evidence_issues": evidence_issues,
        "evidence_origin": evidence_origin,
        "competitive_source": competitive_source,
        "inventory_source": inventory_source,
        "commodity_source": commodity_source,
        "commodity_recommendation_source": commodity_recommendation_source,
        "promotion_ref_id": promotion_ref_id,
        "promotion_source": promotion_source,
    }
    return app.invoke(initial)
