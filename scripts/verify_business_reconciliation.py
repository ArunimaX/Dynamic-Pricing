"""Permanent independent business & financial reconciliation runner (UC4 Phase 5.1-R3B.2V3-A1).

Guarantees:
- Pure SQL aggregates + independent Decimal (ROUND_HALF_UP) arithmetic.
- NEVER calls production agent/engine calculation functions to produce expected values.
- NEVER reads the stored output column being tested as its own expected input.
- Separates assertion categories: POPULATION, STRUCTURAL_INTEGRITY, REFERENTIAL_INTEGRITY,
  BUSINESS_INVARIANT, INDEPENDENT_NUMERIC_RECONCILIATION, LIFECYCLE_RECONCILIATION,
  NEGATIVE_CONTROL.
- Records full source_inputs, rounding_rule, expected/observed/diff, and evidence_reference.
- Scopes checks by world_version, scenario_id, sku, location_id, cycle_id, and business date.
- Catches all N01-N10 negative controls explicitly with zero vacuous PASSes.
"""
from __future__ import annotations

import argparse
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP
import json
import math
from pathlib import Path
import sys
from typing import Any

from sqlalchemy import text

from infra import audit
from infra.db import get_engine
from scripts import recovery_fixture_contract as FX
from scripts.redaction import redact_argv


def _q2(v: Decimal) -> Decimal:
    return v.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _q4(v: Decimal) -> Decimal:
    return v.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def _q6(v: Decimal) -> Decimal:
    return v.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)


def run_reconciliation(db_url: str, *, label: str = "database") -> dict[str, Any]:
    eng = get_engine(db_url)
    assertions: list[dict[str, Any]] = []

    def check(
        case_id: str,
        agent: str,
        category: str,
        measure: str,
        expected: Any,
        observed: Any,
        *,
        rounding_rule: str = "EXACT",
        evidence_ref: str = "",
        source_inputs: dict[str, Any] | None = None,
    ) -> None:
        if isinstance(expected, Decimal) and isinstance(observed, Decimal):
            diff = observed - expected
            ok = diff == Decimal("0")
            exp_s, obs_s, diff_s = str(expected), str(observed), str(diff)
        else:
            ok = expected == observed
            exp_s, obs_s, diff_s = str(expected), str(observed), "0" if ok else "MISMATCH"
        assertions.append({
            "case_id": case_id,
            "agent": agent,
            "assertion_category": category,
            "business_measure": measure,
            "source_inputs": source_inputs or {},
            "expected_value": exp_s,
            "observed_value": obs_s,
            "rounding_rule": rounding_rule,
            "difference": diff_s,
            "evidence_reference": evidence_ref,
            "status": "PASS" if ok else "FAIL",
        })

    wv, sc, as_of = FX.WORLD_VERSION, FX.SCENARIO_ID, FX.AS_OF_DATE
    sku_app, sid, donor = FX.SKU_APP, FX.STORE_ID, FX.DONOR_LOCATION_ID

    with eng.connect() as conn:
        # ==================== 1. COMPETITIVE ====================
        comp_recs = int(conn.execute(text("SELECT count(*) FROM recs.recommendation WHERE agent='competitive'")).scalar_one())
        check("COMP-01", "competitive", "POPULATION", "recommendations_present", True, comp_recs > 0,
              evidence_ref="recs.recommendation")

        comp_bad_chk = int(conn.execute(text(
            "SELECT count(*) FROM recs.recommendation WHERE agent='competitive' AND (content_checksum IS NULL OR length(content_checksum) <> 64)"
        )).scalar_one())
        check("COMP-02", "competitive", "STRUCTURAL_INTEGRITY", "invalid_checksum_count", 0, comp_bad_chk,
              evidence_ref="recs.recommendation.content_checksum")

        comp_app_valid = int(conn.execute(text("""
            SELECT count(*)
            FROM decisions.approval a
            JOIN recs.recommendation r ON r.id = a.recommendation_id
            WHERE r.agent='competitive' AND a.outcome='APPROVED' AND r.status='APPROVED'
              AND a.shown_checksum IS NOT NULL AND length(a.shown_checksum) = 64
        """)).scalar_one())
        check("COMP-03", "competitive", "LIFECYCLE_RECONCILIATION", "valid_competitive_approval_via_service", True, comp_app_valid > 0,
              source_inputs={"actor": FX.PRICING_ACTOR}, evidence_ref="decisions.approval JOIN recs.recommendation")

        comp_conflict_valid = int(conn.execute(text("""
            SELECT count(*)
            FROM recs.revision_conflict rc
            JOIN recs.recommendation r ON r.id = rc.existing_recommendation_id
            WHERE rc.agent='competitive' AND r.status='APPROVED'
              AND rc.incoming_fingerprint IS NOT NULL AND rc.existing_fingerprint IS NOT NULL
              AND rc.incoming_fingerprint <> rc.existing_fingerprint
        """)).scalar_one())
        check("COMP-04", "competitive", "LIFECYCLE_RECONCILIATION", "genuine_revision_conflict_after_approval", True, comp_conflict_valid > 0,
              evidence_ref="recs.revision_conflict JOIN recs.recommendation")

        comp_gap_rows = conn.execute(text("""
            SELECT id, proposal->>'our_price' AS op, proposal->>'comp_price' AS cp, proposal->>'gap_pct' AS gp
            FROM recs.recommendation
            WHERE agent='competitive' AND proposal ? 'our_price' AND proposal ? 'comp_price' AND proposal ? 'gap_pct'
        """)).mappings().all()
        gap_mismatches = 0
        for gr in comp_gap_rows:
            if gr["op"] and gr["cp"] and gr["gp"]:
                op_d, cp_d, gp_d = Decimal(str(gr["op"])), Decimal(str(gr["cp"])), Decimal(str(gr["gp"]))
                if op_d > 0:
                    exp_gp = _q2((op_d - cp_d) / op_d * Decimal("100"))
                    if abs(exp_gp - _q2(gp_d)) > Decimal("0.01"):
                        gap_mismatches += 1
        check("COMP-05", "competitive", "INDEPENDENT_NUMERIC_RECONCILIATION", "price_gap_pct_mismatches", 0, gap_mismatches,
              rounding_rule="ROUND_HALF_UP_2DP", evidence_ref=f"checked_rows={len(comp_gap_rows)}")

        # ==================== 2. INVENTORY ====================
        mv_sum_raw = conn.execute(text("""
            SELECT COALESCE(SUM(quantity), 0) FROM inventory.stock_movement
            WHERE world_version=:w AND scenario_id=:sc AND sku=:sku AND location_id=:loc
        """), {"w": wv, "sc": sc, "sku": sku_app, "loc": donor}).scalar_one()
        mv_sum = int(mv_sum_raw)
        check("INV-01", "inventory", "INDEPENDENT_NUMERIC_RECONCILIATION", "donor_movement_ledger_balance",
              FX.INV_EXPECTED_PHYSICAL, mv_sum,
              source_inputs={"opening_balance": FX.INV_OPENING_BALANCE, "supplier_receipt": FX.INV_SUPPLIER_RECEIPT, "world_version": wv, "location_id": donor},
              evidence_ref="inventory.stock_movement")

        res_act = int(conn.execute(text("""
            SELECT COALESCE(SUM(quantity), 0) FROM inventory.reservation
            WHERE world_version=:w AND scenario_id=:sc AND sku=:sku AND location_id=:loc AND status='ACTIVE'
        """), {"w": wv, "sc": sc, "sku": sku_app, "loc": donor}).scalar_one())
        res_rel = int(conn.execute(text("""
            SELECT COALESCE(SUM(quantity), 0) FROM inventory.reservation
            WHERE world_version=:w AND scenario_id=:sc AND sku=:sku AND location_id=:loc AND status='RELEASED'
        """), {"w": wv, "sc": sc, "sku": sku_app, "loc": donor}).scalar_one())
        check("INV-02", "inventory", "INDEPENDENT_NUMERIC_RECONCILIATION", "donor_active_and_released_reservations",
              (FX.INV_EXPECTED_RESERVED, FX.INV_RELEASED_RESERVATION), (res_act, res_rel),
              source_inputs={"active_expected": FX.INV_ACTIVE_RESERVATION, "released_expected": FX.INV_RELEASED_RESERVATION},
              evidence_ref="inventory.reservation")

        # Per-snapshot direct ATP check (NO summing multiple snapshots!) catches N01
        snaps = conn.execute(text("""
            SELECT snapshot_id, physical_stock, reserved_stock, unavailable_stock,
                   safety_stock, raw_atp, usable_atp, commercially_available
            FROM inventory.snapshot
            WHERE world_version=:w AND scenario_id=:sc AND sku=:sku AND location_id=:loc
        """), {"w": wv, "sc": sc, "sku": sku_app, "loc": donor}).mappings().all()
        exp_usable = FX.INV_EXPECTED_PHYSICAL - FX.INV_EXPECTED_RESERVED
        exp_comm = exp_usable - FX.INV_SAFETY_STOCK
        bad_snaps = [
            str(s["snapshot_id"]) for s in snaps
            if int(s["physical_stock"]) != FX.INV_EXPECTED_PHYSICAL
            or int(s["reserved_stock"]) != FX.INV_EXPECTED_RESERVED
            or int(s["safety_stock"]) != FX.INV_SAFETY_STOCK
            or int(s["raw_atp"]) != exp_usable
            or int(s["usable_atp"]) != exp_usable
            or int(s["commercially_available"]) != exp_comm
        ]
        check("INV-03", "inventory", "INDEPENDENT_NUMERIC_RECONCILIATION", "snapshot_atp_matches_independent_ledger",
              {"count_gt_0": True, "mismatched_snapshots": 0},
              {"count_gt_0": len(snaps) > 0, "mismatched_snapshots": len(bad_snaps)},
              source_inputs={"physical": FX.INV_EXPECTED_PHYSICAL, "reserved": FX.INV_EXPECTED_RESERVED, "safety_stock": FX.INV_SAFETY_STOCK, "expected_usable_atp": exp_usable, "expected_comm_avail": exp_comm},
              evidence_ref=f"inventory.snapshot (count={len(snaps)}, bad={bad_snaps[:3]})")

        recon_rows = conn.execute(text("""
            SELECT expected_stock, observed_stock, difference, status
            FROM inventory.reconciliation
            WHERE world_version=:w AND scenario_id=:sc AND sku=:sku AND location_id=:loc AND business_date=:bd
        """), {"w": wv, "sc": sc, "sku": sku_app, "loc": donor, "bd": as_of}).mappings().all()
        recon_ok = len(recon_rows) > 0 and all(
            int(r["expected_stock"]) == FX.INV_EXPECTED_PHYSICAL
            and int(r["observed_stock"]) == FX.INV_EXPECTED_PHYSICAL
            and int(r["difference"]) == 0
            and r["status"] == "MATCHED"
            for r in recon_rows
        )
        check("INV-04", "inventory", "INDEPENDENT_NUMERIC_RECONCILIATION", "inventory_reconciliation_matched_200",
              True, recon_ok, evidence_ref=f"inventory.reconciliation (rows={len(recon_rows)})")

        sh_row = conn.execute(text("""
            SELECT s.shipment_id, s.ordered_qty, s.expected_qty, s.received_qty, s.status,
                   (SELECT COALESCE(SUM(l.received_qty),0) FROM inventory.inbound_receipt_link l WHERE l.shipment_id=s.shipment_id) AS linked_qty,
                   (SELECT count(*) FROM inventory.inbound_eta_revision r WHERE r.shipment_id=s.shipment_id) AS rev_cnt
            FROM inventory.inbound_shipment s
            WHERE s.world_version=:w AND s.scenario_id=:sc AND s.sku=:sku AND s.destination_location_id=:loc
            LIMIT 1
        """), {"w": wv, "sc": sc, "sku": sku_app, "loc": donor}).mappings().first()
        sh_ok = (
            sh_row is not None
            and int(sh_row["ordered_qty"]) == FX.INV_SHIPMENT_ORDERED_QTY
            and int(sh_row["expected_qty"]) == FX.INV_SHIPMENT_EXPECTED_QTY
            and int(sh_row["received_qty"]) == FX.INV_SHIPMENT_RECEIVED_QTY
            and int(sh_row["linked_qty"]) == FX.INV_SHIPMENT_RECEIVED_QTY
            and int(sh_row["expected_qty"]) - int(sh_row["received_qty"]) == FX.INV_SHIPMENT_OUTSTANDING_QTY
            and sh_row["status"] == "PARTIALLY_RECEIVED"
            and int(sh_row["rev_cnt"]) >= 3
        )
        check("INV-05", "inventory", "INDEPENDENT_NUMERIC_RECONCILIATION", "inbound_shipment_receipt_eta_reconciliation",
              True, sh_ok,
              source_inputs={"ordered": FX.INV_SHIPMENT_ORDERED_QTY, "received": FX.INV_SHIPMENT_RECEIVED_QTY, "outstanding": FX.INV_SHIPMENT_OUTSTANDING_QTY, "min_eta_revisions": 3},
              evidence_ref="inventory.inbound_shipment + inbound_receipt_link + inbound_eta_revision")

        inv_app_cnt = int(conn.execute(text("""
            SELECT count(*) FROM inventory.approval a
            JOIN inventory.recommendation r ON r.recommendation_id = a.recommendation_id
            WHERE r.world_version=:w AND r.sku=:sku AND a.outcome='APPROVED' AND r.status='APPROVED'
        """), {"w": wv, "sku": sku_app}).scalar_one())
        check("INV-06", "inventory", "LIFECYCLE_RECONCILIATION", "inventory_approval_via_store", True, inv_app_cnt > 0,
              evidence_ref="inventory.approval JOIN inventory.recommendation")

        pc_row = conn.execute(text("""
            SELECT COALESCE(SUM(committed_qty), 0) AS qty, count(*) AS cnt
            FROM inventory.planning_commitment pc
            JOIN inventory.recommendation r ON r.recommendation_id = pc.recommendation_id
            WHERE r.world_version=:w AND r.sku=:sku AND pc.status='ACTIVE'
        """), {"w": wv, "sku": sku_app}).mappings().one()
        pc_qty = int(pc_row["qty"])
        check("INV-07", "inventory", "BUSINESS_INVARIANT", "planning_commitment_present_and_within_comm_avail",
              True, int(pc_row["cnt"]) > 0 and 0 < pc_qty <= exp_comm,
              source_inputs={"commercially_available_before": exp_comm, "committed_qty": pc_qty, "post_commitment_available": exp_comm - pc_qty},
              evidence_ref="inventory.planning_commitment")

        # ==================== 3. FORECASTING & REPLENISHMENT ====================
        fc_runs = conn.execute(text("""
            SELECT fr.run_id, fr.horizon_days, fr.row_count, fr.model_id,
                   (SELECT count(*) FROM forecasting.daily_forecast df WHERE df.run_id = fr.run_id) AS actual_rows
            FROM forecasting.forecast_run fr
            WHERE fr.world_version=:w AND fr.scenario_id=:sc AND fr.origin_date=:od
        """), {"w": wv, "sc": sc, "od": as_of}).mappings().all()
        obs_horizons = sorted({int(r["horizon_days"]) for r in fc_runs})
        check("FC-01", "forecasting", "POPULATION", "exact_forecast_horizons_1_7_14_28",
              list(FX.FC_HORIZONS), obs_horizons,
              source_inputs={"expected_horizons": list(FX.FC_HORIZONS), "origin_date": as_of.isoformat()},
              evidence_ref="forecasting.forecast_run")

        # Catches N02: ANY empty run or row_count mismatch across ALL runs in world_version
        all_fc_runs = conn.execute(text("""
            SELECT fr.run_id, fr.row_count,
                   (SELECT count(*) FROM forecasting.daily_forecast df WHERE df.run_id = fr.run_id) AS actual_rows
            FROM forecasting.forecast_run fr
            WHERE fr.world_version=:w
        """), {"w": wv}).mappings().all()
        bad_runs = [str(r["run_id"]) for r in all_fc_runs if int(r["actual_rows"]) == 0 or int(r["actual_rows"]) != int(r["row_count"])]
        check("FC-02", "forecasting", "STRUCTURAL_INTEGRITY", "forecast_runs_non_empty_and_row_count_consistent",
              {"runs_gt_0": True, "bad_runs": 0},
              {"runs_gt_0": len(all_fc_runs) > 0, "bad_runs": len(bad_runs)},
              evidence_ref=f"forecasting.forecast_run (total={len(all_fc_runs)}, bad={bad_runs[:3]})")

        # Catches N03: exact 1+7+14+28 = 50 steps, exact dates, zero duplicates, exact seasonal_naive oracle!
        traj_bad = 0
        total_pts = 0
        val_mismatches = 0
        tail7 = list(FX.FC_HISTORY_28D[-7:])
        for h in FX.FC_HORIZONS:
            pts = conn.execute(text("""
                SELECT df.horizon_step, df.target_date, df.point_forecast, df.model_id
                FROM forecasting.daily_forecast df
                JOIN forecasting.forecast_run fr ON fr.run_id = df.run_id
                WHERE fr.world_version=:w AND fr.scenario_id=:sc AND fr.origin_date=:od
                  AND fr.horizon_days=:h AND df.sku=:sku AND df.store_id=:s
                ORDER BY df.horizon_step
            """), {"w": wv, "sc": sc, "od": as_of, "h": h, "sku": sku_app, "s": sid}).mappings().all()
            steps = [int(p["horizon_step"]) for p in pts]
            dates = [p["target_date"] for p in pts]
            exp_steps = list(range(1, h + 1))
            exp_dates = [as_of + timedelta(days=k) for k in exp_steps]
            if steps != exp_steps or dates != exp_dates:
                traj_bad += 1
            for p in pts:
                k = int(p["horizon_step"])
                exp_val = Decimal(str(tail7[(k - 1) % 7]))
                if Decimal(str(p["point_forecast"])) != exp_val or p["model_id"] != FX.FC_MODEL_ID:
                    val_mismatches += 1
            total_pts += len(pts)

        check("FC-03", "forecasting", "INDEPENDENT_NUMERIC_RECONCILIATION", "complete_50_point_trajectories_exact_dates",
              {"total_points": FX.FC_EXPECTED_TOTAL_ROWS, "bad_horizons": 0},
              {"total_points": total_pts, "bad_horizons": traj_bad},
              source_inputs={"horizons": list(FX.FC_HORIZONS), "expected_total": FX.FC_EXPECTED_TOTAL_ROWS},
              evidence_ref="forecasting.daily_forecast")

        check("FC-04", "forecasting", "INDEPENDENT_NUMERIC_RECONCILIATION", "seasonal_naive_point_value_oracle_mismatches",
              0, val_mismatches,
              source_inputs={"weekly_pattern": list(FX.FC_WEEKLY_PATTERN), "model_id": FX.FC_MODEL_ID},
              evidence_ref="forecasting.daily_forecast.point_forecast")

        fc_bad_q = int(conn.execute(text("""
            SELECT count(*) FROM forecasting.daily_forecast
            WHERE world_version=:w AND (p10 > p25 OR p25 > p50 OR p50 > p75 OR p75 > p90 OR p90 > p95)
        """), {"w": wv}).scalar_one())
        check("FC-05", "forecasting", "BUSINESS_INVARIANT", "quantile_ordering_violations", 0, fc_bad_q,
              evidence_ref="forecasting.daily_forecast")

        risk_row = conn.execute(text("""
            SELECT opening_physical_stock, opening_active_reservations, opening_raw_atp, review_horizon_days, lead_time_days
            FROM forecasting.inventory_risk_assessment
            WHERE world_version=:w AND scenario_id=:sc AND sku=:sku AND location_id=:loc AND origin_date=:od
            LIMIT 1
        """), {"w": wv, "sc": sc, "sku": sku_app, "loc": sid, "od": as_of}).mappings().first()
        risk_ok = (
            risk_row is not None
            and int(risk_row["opening_raw_atp"]) == int(risk_row["opening_physical_stock"]) - int(risk_row["opening_active_reservations"])
            and int(risk_row["opening_physical_stock"]) == FX.FC_OPENING_STOCK
        )
        check("FC-06", "forecasting", "INDEPENDENT_NUMERIC_RECONCILIATION", "inventory_risk_assessment_atp_consistent",
              True, risk_ok, evidence_ref="forecasting.inventory_risk_assessment")

        # Catches N10: check ALL replenishment_estimate rows in world_version for internal ROP & order-qty consistency!
        repl_rows = conn.execute(text("""
            SELECT estimate_id, origin_date, expected_lead_time_demand, safety_stock_units,
                   reorder_point_units, order_up_to_level, inventory_position,
                   preliminary_required_qty, recommended_order_qty
            FROM forecasting.replenishment_estimate
            WHERE world_version=:w
        """), {"w": wv}).mappings().all()
        repl_bad = 0
        for rr in repl_rows:
            exp_rop = _q4(Decimal(str(rr["expected_lead_time_demand"])) + Decimal(str(rr["safety_stock_units"])))
            obs_rop = _q4(Decimal(str(rr["reorder_point_units"])))
            exp_prelim = max(0, int(math.ceil(float(Decimal(str(rr["order_up_to_level"])) - Decimal(str(rr["inventory_position"]))))))
            if exp_rop != obs_rop or int(rr["preliminary_required_qty"]) != exp_prelim:
                repl_bad += 1
            elif exp_prelim == 0 and int(rr["recommended_order_qty"]) != 0:
                repl_bad += 1
        check("FC-07", "forecasting", "INDEPENDENT_NUMERIC_RECONCILIATION", "replenishment_rop_and_order_qty_invariants",
              {"rows_gt_0": True, "mismatches": 0},
              {"rows_gt_0": len(repl_rows) > 0, "mismatches": repl_bad},
              rounding_rule="ROUND_HALF_UP_4DP",
              evidence_ref=f"forecasting.replenishment_estimate (rows={len(repl_rows)})")

        ref_repl = conn.execute(text("""
            SELECT expected_lead_time_demand FROM forecasting.replenishment_estimate
            WHERE world_version=:w AND scenario_id=:sc AND sku=:sku AND location_id=:loc AND origin_date=:od
            LIMIT 1
        """), {"w": wv, "sc": sc, "sku": sku_app, "loc": sid, "od": as_of}).scalar()
        exp_lt_dem = _q4(Decimal(str(sum(tail7[:FX.FC_LEAD_TIME_DAYS]))))  # 12 + 14 = 26.0000
        check("FC-08", "forecasting", "INDEPENDENT_NUMERIC_RECONCILIATION", "reference_lead_time_demand_exact",
              exp_lt_dem, _q4(Decimal(str(ref_repl))) if ref_repl is not None else Decimal("-1"),
              rounding_rule="ROUND_HALF_UP_4DP",
              source_inputs={"lead_time_days": FX.FC_LEAD_TIME_DAYS, "step_1_2": tail7[:2]},
              evidence_ref="forecasting.replenishment_estimate.expected_lead_time_demand")

        # ==================== 4. COMMODITY ====================
        # Catches N04: check ALL USD->GBP FX quotes match exact deterministic rate 0.785000!
        fx_rows = conn.execute(text("""
            SELECT fx_quote_id, rate, effective_date FROM commodity.fx_quote
            WHERE base_currency='USD' AND quote_currency='GBP' AND effective_date <= :od
        """), {"od": as_of}).mappings().all()
        fx_bad = [str(r["rate"]) for r in fx_rows if _q6(Decimal(str(r["rate"]))) != _q6(FX.CMDT_USD_TO_GBP_FX)]
        check("CMDT-01", "commodity", "INDEPENDENT_NUMERIC_RECONCILIATION", "usd_to_gbp_fx_rate_exact",
              {"rows_gt_0": True, "wrong_rate_rows": 0},
              {"rows_gt_0": len(fx_rows) > 0, "wrong_rate_rows": len(fx_bad)},
              rounding_rule="EXACT_6DP",
              source_inputs={"expected_usd_to_gbp": str(FX.CMDT_USD_TO_GBP_FX)},
              evidence_ref=f"commodity.fx_quote (rows={len(fx_rows)}, bad={fx_bad})")

        usd_quotes = conn.execute(text("""
            SELECT quote_id, price, currency, fx_rate_applied, normalized_price_gbp, fx_quote_id
            FROM commodity.market_quote WHERE commodity_id=:cid
        """), {"cid": FX.CMDT_USD_ID}).mappings().all()
        exp_norm = _q4(FX.CMDT_USD_PRICE * FX.CMDT_USD_TO_GBP_FX)  # 188.4000
        q_bad = sum(
            1 for q in usd_quotes
            if q["currency"] != "USD"
            or q["fx_quote_id"] is None
            or _q6(Decimal(str(q["fx_rate_applied"]))) != _q6(FX.CMDT_USD_TO_GBP_FX)
            or _q4(Decimal(str(q["normalized_price_gbp"]))) != exp_norm
        )
        check("CMDT-02", "commodity", "INDEPENDENT_NUMERIC_RECONCILIATION", "usd_wheat_normalized_gbp_quote_188_40",
              {"rows_gt_0": True, "mismatches": 0},
              {"rows_gt_0": len(usd_quotes) > 0, "mismatches": q_bad},
              rounding_rule="ROUND_HALF_UP_4DP",
              source_inputs={"usd_price": str(FX.CMDT_USD_PRICE), "fx_rate": str(FX.CMDT_USD_TO_GBP_FX), "expected_gbp": str(exp_norm)},
              evidence_ref="commodity.market_quote:WHEAT-USD")

        gbp_quotes = conn.execute(text("""
            SELECT price, fx_rate_applied, normalized_price_gbp FROM commodity.market_quote WHERE commodity_id=:cid
        """), {"cid": FX.CMDT_GBP_ID}).mappings().all()
        gbp_ok = len(gbp_quotes) > 0 and all(
            Decimal(str(q["fx_rate_applied"])) == Decimal("1")
            and _q4(Decimal(str(q["normalized_price_gbp"]))) == _q4(FX.CMDT_GBP_PRICE)
            for q in gbp_quotes
        )
        check("CMDT-03", "commodity", "INDEPENDENT_NUMERIC_RECONCILIATION", "domestic_gbp_quote_identity_conversion",
              True, gbp_ok,
              source_inputs={"gbp_price": str(FX.CMDT_GBP_PRICE), "fx_rate": "1"},
              evidence_ref="commodity.market_quote:SUGAR-UK")

        exp_row = conn.execute(text("""
            SELECT material_qty_per_unit FROM commodity.product_exposure WHERE exposure_id=:eid
        """), {"eid": FX.CMDT_EXPOSURE_ID}).scalar()
        mat_contrib = _q4(exp_norm * Decimal(str(exp_row))) if exp_row is not None else Decimal("-1")
        check("CMDT-04", "commodity", "INDEPENDENT_NUMERIC_RECONCILIATION", "material_contribution_gbp_0_9420",
              FX.CMDT_USD_MATERIAL_CONTRIB_GBP, mat_contrib,
              rounding_rule="ROUND_HALF_UP_4DP",
              source_inputs={"normalized_gbp": str(exp_norm), "exposure_tonnes": str(FX.CMDT_USD_EXPOSURE_TONNES)},
              evidence_ref=f"commodity.product_exposure:{FX.CMDT_EXPOSURE_ID}")

        cf_row = conn.execute(text("""
            SELECT r.horizon_days, (SELECT count(*) FROM commodity.forecast_point p WHERE p.run_id=r.run_id) AS pts
            FROM commodity.forecast_run r WHERE r.commodity_id=:cid ORDER BY r.created_at DESC LIMIT 1
        """), {"cid": FX.CMDT_USD_ID}).mappings().first()
        check("CMDT-05", "commodity", "STRUCTURAL_INTEGRITY", "commodity_forecast_points_match_horizon",
              True, cf_row is not None and int(cf_row["pts"]) == int(cf_row["horizon_days"]),
              evidence_ref="commodity.forecast_run & forecast_point")

        ce_row = conn.execute(text("""
            SELECT previous_unit_cost, projected_unit_cost, raw_material_saving_per_unit,
                   effective_saving_per_unit, cost_status
            FROM commodity.cost_estimate
            WHERE world_version=:w AND scenario_id=:sc AND sku=:sku AND commodity_id=:cid AND as_of_date=:od
            LIMIT 1
        """), {"w": wv, "sc": sc, "sku": sku_app, "cid": FX.CMDT_USD_ID, "od": as_of}).mappings().first()
        cm_app = int(conn.execute(text("""
            SELECT count(*) FROM commodity.approval a
            JOIN commodity.recommendation r ON r.recommendation_id = a.recommendation_id
            WHERE r.world_version=:w AND r.sku=:sku AND a.outcome='APPROVED' AND r.status='APPROVED'
        """), {"w": wv, "sku": sku_app}).scalar_one())
        ce_ok = (
            ce_row is not None
            and _q4(Decimal(str(ce_row["previous_unit_cost"]))) == FX.CMDT_PREV_UNIT_COST
            and _q4(Decimal(str(ce_row["projected_unit_cost"]))) == FX.CMDT_PREV_UNIT_COST
            and ce_row["cost_status"] == "ESTIMATE"
            and cm_app > 0
        )
        check("CMDT-06", "commodity", "INDEPENDENT_NUMERIC_RECONCILIATION", "cost_estimate_and_approval_consistent",
              True, ce_ok, evidence_ref="commodity.cost_estimate & commodity.approval")

        # ==================== 5. COMMERCIAL ====================
        comm_rows = conn.execute(text("""
            SELECT recommendation_id, sku, world_version, scenario_id, selected_action,
                   alternatives, revenue_impact_vs_hold, gross_margin_impact_vs_hold,
                   inventory_ref_id, commodity_ref_id, evidence_snapshot
            FROM commercial.recommendation
            WHERE world_version=:w AND scenario_id=:sc
        """), {"w": wv, "sc": sc}).mappings().all()

        ref_comm = next((r for r in comm_rows if r["sku"] == sku_app and r["evidence_snapshot"]), None)
        exp_hold_g = _q2((FX.COMM_CURRENT_PRICE - FX.COMM_UNIT_COST) * FX.COMM_HOLD_DEMAND)  # 399.50
        exp_match_g = _q2((FX.COMM_MATCH_PRICE - FX.COMM_UNIT_COST) * FX.COMM_MATCH_DEMAND)  # 454.35
        exp_diff_g = _q2(exp_match_g - exp_hold_g)  # 54.85
        ref_comm_ok = False
        if ref_comm is not None:
            alts = ref_comm["alternatives"]
            if isinstance(alts, str):
                alts = json.loads(alts)
            by_act = {a["action_type"]: a for a in alts}
            h_alt = by_act.get("HOLD_CURRENT_PRICE")
            m_alt = by_act.get("MATCH_COMPETITOR")
            if h_alt and m_alt:
                ref_comm_ok = (
                    _q2(Decimal(str(h_alt["expected_product_contribution"]))) == exp_hold_g
                    and _q2(Decimal(str(m_alt["expected_product_contribution"]))) == exp_match_g
                    and _q2(Decimal(str(m_alt["incremental_contribution_vs_hold"]))) == exp_diff_g
                )
        check("COMM-01", "commercial", "INDEPENDENT_NUMERIC_RECONCILIATION", "reference_hold_match_gross_contribution",
              True, ref_comm_ok,
              rounding_rule="ROUND_HALF_UP_2DP",
              source_inputs={"cur_p": str(FX.COMM_CURRENT_PRICE), "match_p": str(FX.COMM_MATCH_PRICE), "cost": str(FX.COMM_UNIT_COST), "hold_dem": FX.COMM_HOLD_DEMAND, "match_dem": FX.COMM_MATCH_DEMAND, "expected_hold": str(exp_hold_g), "expected_match": str(exp_match_g), "expected_diff": str(exp_diff_g)},
              evidence_ref="commercial.recommendation.alternatives")

        # Catches N06: ALL commercial.recommendation rows must match their selected alternative!
        comm_act_bad = 0
        for r in comm_rows:
            alts = r["alternatives"]
            if isinstance(alts, str):
                alts = json.loads(alts)
            sel = next((a for a in alts if a.get("action_type") == r["selected_action"]), None)
            if sel is None:
                comm_act_bad += 1
            elif _q2(Decimal(str(sel.get("incremental_contribution_vs_hold", "-999999")))) != _q2(Decimal(str(r["gross_margin_impact_vs_hold"]))):
                comm_act_bad += 1
        check("COMM-02", "commercial", "INDEPENDENT_NUMERIC_RECONCILIATION", "all_commercial_rows_match_selected_alternative",
              {"rows_gt_0": True, "mismatches": 0},
              {"rows_gt_0": len(comm_rows) > 0, "mismatches": comm_act_bad},
              evidence_ref=f"commercial.recommendation (rows={len(comm_rows)})")

        comm_bad_inv = int(conn.execute(text("""
            SELECT count(*) FROM commercial.recommendation c
            LEFT JOIN inventory.recommendation i ON i.recommendation_id = c.inventory_ref_id
            WHERE c.world_version=:w AND c.inventory_ref_id IS NOT NULL
              AND (i.recommendation_id IS NULL OR i.sku <> c.sku OR i.world_version <> c.world_version)
        """), {"w": wv}).scalar_one())
        comm_bad_cmdt = int(conn.execute(text("""
            SELECT count(*) FROM commercial.recommendation c
            LEFT JOIN commodity.cost_estimate m ON m.estimate_id = c.commodity_ref_id
            WHERE c.world_version=:w AND c.commodity_ref_id IS NOT NULL
              AND (m.estimate_id IS NULL OR m.sku <> c.sku OR m.world_version <> c.world_version)
        """), {"w": wv}).scalar_one())
        check("COMM-03", "commercial", "REFERENTIAL_INTEGRITY", "scoped_inventory_and_commodity_upstream_refs",
              0, comm_bad_inv + comm_bad_cmdt,
              evidence_ref="commercial.recommendation -> inventory.recommendation / commodity.cost_estimate")

        # Catches N07: EVERY commercial.recommendation row must carry a valid matching promotion_ref_id!
        comm_bad_promo = 0
        for r in comm_rows:
            snap = r["evidence_snapshot"]
            if isinstance(snap, str):
                snap = json.loads(snap)
            pref = (snap or {}).get("promotion_ref_id")
            if not pref:
                comm_bad_promo += 1
                continue
            ok_p = conn.execute(text("""
                SELECT 1 FROM promotion.recommendation
                WHERE recommendation_id = :pid AND world_version=:w AND scenario_id=:sc AND sku=:sku
            """), {"pid": pref, "w": r["world_version"], "sc": r["scenario_id"], "sku": r["sku"]}).first()
            if ok_p is None:
                comm_bad_promo += 1
        check("COMM-04", "commercial", "REFERENTIAL_INTEGRITY", "all_commercial_rows_have_valid_promotion_ref",
              {"rows_gt_0": True, "missing_or_invalid_refs": 0},
              {"rows_gt_0": len(comm_rows) > 0, "missing_or_invalid_refs": comm_bad_promo},
              evidence_ref="commercial.recommendation.evidence_snapshot.promotion_ref_id")

        comm_app_cnt = int(conn.execute(text("""
            SELECT count(*) FROM commercial.approval a
            JOIN commercial.recommendation r ON r.recommendation_id = a.recommendation_id
            WHERE r.world_version=:w
        """), {"w": wv}).scalar_one())
        check("COMM-05", "commercial", "LIFECYCLE_RECONCILIATION", "commercial_decision_record_present", True, comm_app_cnt > 0,
              evidence_ref="commercial.approval")

        # ==================== 6. PROMOTION (NON-CIRCULAR, R3B.2V3-B!) ====================
        def _resolve_independent_stock(
            target_sku: str, target_scope: str, bdate: Any,
        ) -> tuple[int | None, dict[str, Any]]:
            """Pure-SQL independent authoritative available stock resolver (ledger -> snapshot -> facts)."""
            if target_scope.upper() == "ALL":
                locs = [
                    str(r[0])
                    for r in conn.execute(
                        text("SELECT store_id FROM core.store WHERE world_version=:w ORDER BY store_id"),
                        {"w": wv},
                    ).all()
                ]
            else:
                exists_s = conn.execute(
                    text("SELECT 1 FROM core.store WHERE store_id=:s AND world_version=:w LIMIT 1"),
                    {"s": target_scope, "w": wv},
                ).scalar()
                locs = [target_scope] if exists_s is not None else []
            if not locs:
                return None, {"locations": [], "complete": False, "sources": {}}
            total = 0
            per_loc: dict[str, Any] = {}
            for loc in locs:
                mv_row = conn.execute(text("""
                    SELECT count(*) AS cnt, COALESCE(SUM(quantity), 0) AS qty
                    FROM inventory.stock_movement
                    WHERE world_version=:w AND scenario_id=:sc AND sku=:sku AND location_id=:loc AND business_date <= :bd
                """), {"w": wv, "sc": sc, "sku": target_sku, "loc": loc, "bd": bdate}).mappings().one()
                if int(mv_row["cnt"]) > 0:
                    phys = int(mv_row["qty"])
                    src_lbl = "inventory.stock_movement"
                else:
                    snap_phys = conn.execute(text("""
                        SELECT physical_stock FROM inventory.snapshot
                        WHERE world_version=:w AND scenario_id=:sc AND sku=:sku AND location_id=:loc
                        ORDER BY business_cutoff DESC, knowledge_cutoff DESC LIMIT 1
                    """), {"w": wv, "sc": sc, "sku": target_sku, "loc": loc}).scalar()
                    if snap_phys is not None:
                        phys = int(snap_phys)
                        src_lbl = "inventory.snapshot"
                    else:
                        fact_oh = conn.execute(text("""
                            SELECT on_hand FROM facts.stock_snapshot
                            WHERE world_version=:w AND sku=:sku AND store_id=:loc AND snapshot_date <= :bd
                            ORDER BY snapshot_date DESC LIMIT 1
                        """), {"w": wv, "sku": target_sku, "loc": loc, "bd": bdate}).scalar()
                        if fact_oh is None:
                            return None, {"locations": locs, "complete": False, "missing_location": loc, "sources": per_loc}
                        phys = int(fact_oh)
                        src_lbl = "facts.stock_snapshot"
                res_qty = int(conn.execute(text("""
                    SELECT COALESCE(SUM(quantity), 0) FROM inventory.reservation
                    WHERE world_version=:w AND scenario_id=:sc AND sku=:sku AND location_id=:loc AND status='ACTIVE'
                """), {"w": wv, "sc": sc, "sku": target_sku, "loc": loc}).scalar_one())
                comm_qty = int(conn.execute(text("""
                    SELECT COALESCE(SUM(committed_qty), 0) FROM inventory.planning_commitment
                    WHERE world_version=:w AND scenario_id=:sc AND sku=:sku AND source_location_id=:loc AND status='ACTIVE'
                """), {"w": wv, "sc": sc, "sku": target_sku, "loc": loc}).scalar_one())
                avail = max(0, phys - res_qty - comm_qty)
                total += avail
                per_loc[loc] = {"source": src_lbl, "physical": phys, "active_reservations": res_qty, "active_commitments": comm_qty, "available": avail}
            return total, {"locations": locs, "complete": True, "sources": per_loc}

        def _parse_json_obj(val: Any) -> dict[str, Any]:
            if isinstance(val, str):
                parsed = json.loads(val)
                return parsed if isinstance(parsed, dict) else {}
            return dict(val) if isinstance(val, dict) else {}

        def _selected_alt_econ(raw_alts: Any) -> dict[str, Any] | None:
            if isinstance(raw_alts, str):
                raw_alts = json.loads(raw_alts)
            if not isinstance(raw_alts, list):
                return None
            sel = next((a for a in raw_alts if isinstance(a, dict) and a.get("is_selected")), None)
            if sel is None or not isinstance(sel.get("economics"), dict):
                return None
            return sel["economics"]

        def _resolve_auth_funding(
            funding_id_raw: Any,
            *,
            rec_wv: str,
            rec_sc: str,
            rec_sku: str,
            rec_cur: str,
            win_start: Any,
        ) -> tuple[Any | None, list[str]]:
            if not funding_id_raw or not isinstance(funding_id_raw, str):
                return None, ["MISSING_FUNDING_ID"]
            try:
                from uuid import UUID as _UUID
                fid_u = _UUID(funding_id_raw.strip())
            except ValueError:
                return None, [f"MALFORMED_FUNDING_ID:{funding_id_raw!r}"]
            ft = conn.execute(text("""
                SELECT funding_id, world_version, scenario_id, sku, currency,
                       per_unit_funding, cap_amount, verified, valid_from, valid_to
                FROM promotion.funding_term
                WHERE funding_id = :fid
            """), {"fid": fid_u}).mappings().first()
            if ft is None:
                return None, [f"FUNDING_ID_NOT_FOUND:{fid_u}"]
            errs: list[str] = []
            if str(ft["world_version"]) != rec_wv:
                errs.append("WORLD_VERSION_MISMATCH")
            if str(ft["scenario_id"]) != rec_sc:
                errs.append("SCENARIO_ID_MISMATCH")
            if str(ft["sku"]) != rec_sku:
                errs.append("SKU_MISMATCH")
            if str(ft["currency"]).strip() != rec_cur.strip():
                errs.append("CURRENCY_MISMATCH")
            if not bool(ft["verified"]):
                errs.append("FUNDING_NOT_VERIFIED")
            if ft["valid_from"] > win_start or (ft["valid_to"] is not None and ft["valid_to"] < win_start):
                errs.append("OUTSIDE_FUNDING_WINDOW")
            return (ft if not errs else None), errs

        promo_ref = conn.execute(text("""
            SELECT recommendation_id, world_version, scenario_id, sku, store_scope, currency,
                   business_date, window_start, window_end,
                   regular_price, recommended_promo_price, available_stock_units,
                   fulfilled_units, unmet_demand_units,
                   net_contribution, delta_vs_baseline, funding_applied,
                   incremental_fixed_cost, source_inputs_json, alternatives_json
            FROM promotion.recommendation
            WHERE world_version=:w AND scenario_id=:sc AND sku=:sku
            ORDER BY created_at ASC LIMIT 1
        """), {"w": wv, "sc": sc, "sku": sku_app}).mappings().first()

        if promo_ref is not None:
            ref_si = _parse_json_obj(promo_ref["source_inputs_json"])
            ref_econ = _selected_alt_econ(promo_ref["alternatives_json"])
            auth_stock, stock_ev = _resolve_independent_stock(sku_app, str(promo_ref["store_scope"]), promo_ref["business_date"])
            exp_avail = auth_stock if auth_stock is not None else -1
            # Independently derive expected demand, fulfilled units, and unmet demand from reference contract + DB stock
            exp_demand = FX.PROMO_DEMAND_UNITS
            exp_ful = min(exp_demand, exp_avail) if exp_avail >= 0 else -1
            exp_unmet = max(0, exp_demand - exp_ful) if exp_ful >= 0 else -1
            obs_demand = int(ref_econ["expected_demand_units"]) if (ref_econ and "expected_demand_units" in ref_econ) else None
            obs_avail = int(promo_ref["available_stock_units"])
            obs_ful = int(promo_ref["fulfilled_units"])
            obs_unmet = int(promo_ref["unmet_demand_units"])

            # PROMO-07: Non-circular independent fulfillment/demand/stock/unmet verification (catches N11!)
            check("PROMO-07", "promotion", "INDEPENDENT_NUMERIC_RECONCILIATION", "independent_demand_stock_fulfilled_unmet",
                  {"expected_demand": exp_demand, "available_stock": exp_avail, "fulfilled_units": exp_ful, "unmet_demand_units": exp_unmet},
                  {"expected_demand": obs_demand, "available_stock": obs_avail, "fulfilled_units": obs_ful, "unmet_demand_units": obs_unmet},
                  rounding_rule="EXACT_INTEGER",
                  source_inputs={"reference_expected_demand": exp_demand, "reference_available_stock": FX.PROMO_AVAILABLE_STOCK, "inventory_evidence": stock_ev},
                  evidence_ref=f"promotion.recommendation:{sku_app} vs authoritative inventory")

            # Resolve funding STRICTLY by selected funding_id (NO arbitrary LIMIT 1!)
            ref_fid = ref_si.get("funding_id")
            ft_row, ft_errs = _resolve_auth_funding(
                ref_fid,
                rec_wv=str(promo_ref["world_version"]),
                rec_sc=str(promo_ref["scenario_id"]),
                rec_sku=str(promo_ref["sku"]),
                rec_cur=str(promo_ref["currency"]),
                win_start=promo_ref["window_start"],
            )
            if ft_row is not None and exp_ful >= 0:
                raw_fund = Decimal(str(ft_row["per_unit_funding"])) * Decimal(exp_ful)
                if ft_row["cap_amount"] is not None:
                    raw_fund = min(raw_fund, Decimal(str(ft_row["cap_amount"])))
                exp_fund = _q2(raw_fund)
            else:
                exp_fund = Decimal("0.00")

            # PROMO-01: Non-circular supplier funding using INDEPENDENTLY derived fulfilled units (catches N11, N12!)
            check("PROMO-01", "promotion", "INDEPENDENT_NUMERIC_RECONCILIATION", "non_circular_supplier_funding_applied",
                  {"funding_valid": True, "funding_errors": [], "funding_applied": str(exp_fund)},
                  {"funding_valid": ft_row is not None, "funding_errors": ft_errs, "funding_applied": str(_q2(Decimal(str(promo_ref["funding_applied"]))))},
                  rounding_rule="ROUND_HALF_UP_2DP",
                  source_inputs={
                      "selected_funding_id": ref_fid,
                      "auth_per_unit_funding": str(ft_row["per_unit_funding"]) if ft_row else None,
                      "auth_cap_amount": str(ft_row["cap_amount"]) if ft_row else None,
                      "independently_derived_fulfilled_units": exp_ful,
                      "stored_fulfilled_units": obs_ful,
                  },
                  evidence_ref=f"promotion.funding_term:{ref_fid} vs promotion.recommendation.funding_applied")

            # PROMO-02: Non-circular baseline, gross revenue, COGS, fixed cost, net & delta contribution
            # Observed baseline NEVER compares expected to itself:
            #   implied_baseline = net_contribution - delta_vs_baseline (persisted economic columns)
            #   alt_baseline     = selected alternative economics.baseline_contribution (when present)
            exp_base = _q2((FX.PROMO_REGULAR_PRICE - FX.PROMO_UNIT_COST) * Decimal(FX.PROMO_BASELINE_UNITS))
            exp_rev = _q2(FX.PROMO_PRICE * Decimal(exp_ful)) if exp_ful >= 0 else Decimal("-1.00")
            exp_cogs = _q2(FX.PROMO_UNIT_COST * Decimal(exp_ful)) if exp_ful >= 0 else Decimal("-1.00")
            exp_fixed = _q2(FX.PROMO_FIXED_COST)
            exp_net = _q2((FX.PROMO_PRICE - FX.PROMO_UNIT_COST) * Decimal(exp_ful) + exp_fund - FX.PROMO_FIXED_COST) if exp_ful >= 0 else Decimal("-1.00")
            exp_delta = _q2(exp_net - exp_base)

            obs_net = _q2(Decimal(str(promo_ref["net_contribution"])))
            obs_delta = _q2(Decimal(str(promo_ref["delta_vs_baseline"])))
            obs_fixed = _q2(Decimal(str(promo_ref["incremental_fixed_cost"])))
            obs_base_implied = _q2(obs_net - obs_delta)
            obs_rev = _q2(Decimal(str(ref_econ["promo_revenue"]))) if (ref_econ and "promo_revenue" in ref_econ) else None
            obs_cogs = _q2(Decimal(str(ref_econ["variable_cogs"]))) if (ref_econ and "variable_cogs" in ref_econ) else None
            obs_base_alt = _q2(Decimal(str(ref_econ["baseline_contribution"]))) if (ref_econ and "baseline_contribution" in ref_econ) else None

            check("PROMO-02", "promotion", "INDEPENDENT_NUMERIC_RECONCILIATION", "non_circular_full_economic_decomposition",
                  {
                      "baseline_implied": str(exp_base),
                      "baseline_alt": str(exp_base),
                      "gross_revenue": str(exp_rev),
                      "variable_cogs": str(exp_cogs),
                      "fixed_cost": str(exp_fixed),
                      "net_contribution": str(exp_net),
                      "delta_vs_baseline": str(exp_delta),
                  },
                  {
                      "baseline_implied": str(obs_base_implied),
                      "baseline_alt": str(obs_base_alt) if obs_base_alt is not None else None,
                      "gross_revenue": str(obs_rev) if obs_rev is not None else None,
                      "variable_cogs": str(obs_cogs) if obs_cogs is not None else None,
                      "fixed_cost": str(obs_fixed),
                      "net_contribution": str(obs_net),
                      "delta_vs_baseline": str(obs_delta),
                  },
                  rounding_rule="ROUND_HALF_UP_2DP",
                  source_inputs={
                      "regular_price": str(FX.PROMO_REGULAR_PRICE),
                      "promo_price": str(FX.PROMO_PRICE),
                      "unit_cost": str(FX.PROMO_UNIT_COST),
                      "baseline_units": FX.PROMO_BASELINE_UNITS,
                      "independently_derived_fulfilled_units": exp_ful,
                      "fixed_cost": str(FX.PROMO_FIXED_COST),
                      "independent_funding": str(exp_fund),
                      "observed_baseline_derivation": "net_contribution - delta_vs_baseline AND selected alternative economics.baseline_contribution",
                  },
                  evidence_ref=f"promotion.recommendation:{sku_app}")
        else:
            for cid_miss in ("PROMO-07", "PROMO-01", "PROMO-02"):
                check(cid_miss, "promotion", "POPULATION", "reference_promo_present", True, False,
                      evidence_ref="promotion.recommendation")

        # All-row promotion verification: PROMO-03 (entitlement), PROMO-08 (funding_id), PROMO-09 (provenance), PROMO-10 (baseline & demand)
        all_promos = conn.execute(text("""
            SELECT recommendation_id, world_version, scenario_id, sku, store_scope, currency,
                   window_start, window_end, regular_price, recommended_promo_price,
                   available_stock_units, fulfilled_units, unmet_demand_units,
                   net_contribution, delta_vs_baseline, funding_applied,
                   incremental_fixed_cost, source_inputs_json, alternatives_json
            FROM promotion.recommendation WHERE world_version=:w
        """), {"w": wv}).mappings().all()

        excess_fund_rows: list[dict[str, Any]] = []
        bad_funding_id_rows: list[dict[str, Any]] = []
        bad_funding_prov_rows: list[dict[str, Any]] = []
        bad_baseline_or_demand_rows: list[dict[str, Any]] = []

        for pr in all_promos:
            rid_s = str(pr["recommendation_id"])
            si = _parse_json_obj(pr["source_inputs_json"])
            econ = _selected_alt_econ(pr["alternatives_json"])
            fid = si.get("funding_id")
            fver = si.get("funding_verified")
            fpu_raw = si.get("funding_per_unit")
            fcap_raw = si.get("funding_cap")

            # Compute row-level independent fulfilled units from economics if available
            row_ful_stored = int(pr["fulfilled_units"])
            row_avail_stored = int(pr["available_stock_units"])
            row_unmet_stored = int(pr["unmet_demand_units"])
            if econ is not None:
                row_exp_dem = int(econ["expected_demand_units"])
                row_base_u = int(econ["baseline_fulfilled_units"])
                row_ful_indep = min(row_exp_dem, row_avail_stored)
                row_unmet_indep = max(0, row_exp_dem - row_ful_indep)
                if (
                    row_ful_stored != row_ful_indep
                    or row_unmet_stored != row_unmet_indep
                    or int(econ.get("fulfilled_units", -1)) != row_ful_indep
                    or int(econ.get("unmet_demand_units", -1)) != row_unmet_indep
                ):
                    bad_baseline_or_demand_rows.append({
                        "recommendation_id": rid_s, "sku": pr["sku"], "reason": "FULFILLMENT_OR_UNMET_MISMATCH",
                        "expected_fulfilled": row_ful_indep, "observed_fulfilled": row_ful_stored,
                    })
                if "unit_cost" in si and si["unit_cost"] is not None:
                    row_unit_cost = Decimal(str(si["unit_cost"]))
                    row_reg_p = Decimal(str(pr["regular_price"]))
                    row_exp_base = _q2((row_reg_p - row_unit_cost) * Decimal(row_base_u))
                    row_obs_base_implied = _q2(Decimal(str(pr["net_contribution"])) - Decimal(str(pr["delta_vs_baseline"])))
                    row_obs_base_alt = _q2(Decimal(str(econ["baseline_contribution"]))) if "baseline_contribution" in econ else None
                    if row_obs_base_implied != row_exp_base or (row_obs_base_alt is not None and row_obs_base_alt != row_exp_base):
                        bad_baseline_or_demand_rows.append({
                            "recommendation_id": rid_s, "sku": pr["sku"], "reason": "BASELINE_CONTRIBUTION_MISMATCH",
                            "expected_baseline": str(row_exp_base), "observed_implied": str(row_obs_base_implied),
                            "observed_alt": str(row_obs_base_alt) if row_obs_base_alt is not None else None,
                        })
                    if str(pr["sku"]) == sku_app and (row_base_u != FX.PROMO_BASELINE_UNITS or row_exp_dem != FX.PROMO_DEMAND_UNITS):
                        bad_baseline_or_demand_rows.append({
                            "recommendation_id": rid_s, "sku": pr["sku"], "reason": "REFERENCE_UNDERLYING_DEMAND_OR_BASELINE_UNITS_MISMATCH",
                            "expected_baseline_units": FX.PROMO_BASELINE_UNITS, "observed_baseline_units": row_base_u,
                            "expected_demand_units": FX.PROMO_DEMAND_UNITS, "observed_demand_units": row_exp_dem,
                        })
                indep_ful_for_fund = row_ful_indep
            else:
                indep_ful_for_fund = row_ful_stored

            obs_fund = _q2(Decimal(str(pr["funding_applied"])))

            if fid is not None:
                auth_ft, errs = _resolve_auth_funding(
                    fid,
                    rec_wv=str(pr["world_version"]),
                    rec_sc=str(pr["scenario_id"]),
                    rec_sku=str(pr["sku"]),
                    rec_cur=str(pr["currency"]),
                    win_start=pr["window_start"],
                )
                if auth_ft is None:
                    bad_funding_id_rows.append({"recommendation_id": rid_s, "sku": pr["sku"], "funding_id": fid, "errors": errs})
                    max_allowed = Decimal("0.00")
                else:
                    # Validate source_inputs_json funding rate/cap/verified against AUTHORITATIVE DB funding_term!
                    db_fpu = _q4(Decimal(str(auth_ft["per_unit_funding"])))
                    db_fcap = _q4(Decimal(str(auth_ft["cap_amount"]))) if auth_ft["cap_amount"] is not None else None
                    si_fpu = _q4(Decimal(str(fpu_raw))) if fpu_raw is not None else None
                    si_fcap = _q4(Decimal(str(fcap_raw))) if fcap_raw is not None else None
                    prov_errs: list[str] = []
                    if fver is not True:
                        prov_errs.append("SOURCE_INPUT_VERIFIED_FLAG_MISMATCH")
                    if si_fpu != db_fpu:
                        prov_errs.append(f"SOURCE_INPUT_RATE_MISMATCH(si={si_fpu},db={db_fpu})")
                    if si_fcap != db_fcap:
                        prov_errs.append(f"SOURCE_INPUT_CAP_MISMATCH(si={si_fcap},db={db_fcap})")
                    if prov_errs:
                        bad_funding_prov_rows.append({"recommendation_id": rid_s, "sku": pr["sku"], "funding_id": fid, "errors": prov_errs})
                    raw_max = db_fpu * Decimal(indep_ful_for_fund)
                    if db_fcap is not None:
                        raw_max = min(raw_max, db_fcap)
                    max_allowed = _q2(raw_max)
            else:
                si_fpu = _q4(Decimal(str(fpu_raw))) if fpu_raw is not None else Decimal("0.0000")
                if fver is True or si_fpu != Decimal("0.0000") or fcap_raw is not None:
                    bad_funding_prov_rows.append({
                        "recommendation_id": rid_s, "sku": pr["sku"], "funding_id": None,
                        "errors": ["FUNDING_METADATA_PRESENT_WITHOUT_FUNDING_ID"],
                    })
                max_allowed = Decimal("0.00")

            if obs_fund > max_allowed:
                excess_fund_rows.append({
                    "recommendation_id": rid_s, "sku": pr["sku"],
                    "max_allowed_from_authoritative_db": str(max_allowed), "observed_funding": str(obs_fund),
                })

        check("PROMO-03", "promotion", "BUSINESS_INVARIANT", "no_excessive_supplier_funding_across_all_rows",
              {"rows_gt_0": True, "excessive_funding_rows": 0},
              {"rows_gt_0": len(all_promos) > 0, "excessive_funding_rows": len(excess_fund_rows)},
              rounding_rule="ROUND_HALF_UP_2DP",
              source_inputs={"violating_rows": excess_fund_rows[:5]},
              evidence_ref=f"promotion.recommendation JOIN authoritative promotion.funding_term (rows={len(all_promos)})")

        check("PROMO-08", "promotion", "REFERENTIAL_INTEGRITY", "all_selected_funding_ids_valid_and_scoped",
              {"rows_gt_0": True, "invalid_funding_id_rows": 0},
              {"rows_gt_0": len(all_promos) > 0, "invalid_funding_id_rows": len(bad_funding_id_rows)},
              source_inputs={"violating_rows": bad_funding_id_rows[:5]},
              evidence_ref=f"promotion.recommendation.source_inputs_json.funding_id -> promotion.funding_term (rows={len(all_promos)})")

        check("PROMO-09", "promotion", "INDEPENDENT_NUMERIC_RECONCILIATION", "source_inputs_funding_provenance_matches_authoritative_db",
              {"rows_gt_0": True, "provenance_mismatch_rows": 0},
              {"rows_gt_0": len(all_promos) > 0, "provenance_mismatch_rows": len(bad_funding_prov_rows)},
              rounding_rule="EXACT_4DP",
              source_inputs={"violating_rows": bad_funding_prov_rows[:5]},
              evidence_ref=f"source_inputs_json funding rate/cap vs promotion.funding_term (rows={len(all_promos)})")

        check("PROMO-10", "promotion", "INDEPENDENT_NUMERIC_RECONCILIATION", "baseline_contribution_and_demand_evidence_consistent",
              {"rows_gt_0": True, "baseline_or_demand_mismatch_rows": 0},
              {"rows_gt_0": len(all_promos) > 0, "baseline_or_demand_mismatch_rows": len(bad_baseline_or_demand_rows)},
              rounding_rule="ROUND_HALF_UP_2DP",
              source_inputs={"violating_rows": bad_baseline_or_demand_rows[:5]},
              evidence_ref=f"promotion.recommendation baseline & demand evidence (rows={len(all_promos)})")

        promo_app_bud = Decimal(str(conn.execute(text("""
            SELECT COALESCE(SUM(b.reserved_amount),0)
            FROM promotion.budget_reservation b
            JOIN promotion.recommendation r ON r.recommendation_id=b.recommendation_id
            WHERE r.world_version=:w AND r.status='APPROVED'
        """), {"w": wv}).scalar_one()))
        promo_lim_raw = conn.execute(text("SELECT budget_limit FROM promotion.planning_cycle WHERE cycle_id=:c"), {"c": FX.CYCLE_ID}).scalar()
        check("PROMO-04", "promotion", "BUSINESS_INVARIANT", "approved_budget_within_cycle_limit",
              True, promo_lim_raw is not None and promo_app_bud <= Decimal(str(promo_lim_raw)),
              source_inputs={"approved_budget": str(promo_app_bud), "cycle_limit": str(promo_lim_raw)},
              evidence_ref=f"promotion.planning_cycle:{FX.CYCLE_ID}")

        # Explicit ROUND_HALF_UP vs ROUND_HALF_EVEN boundary check
        b1 = _q2(Decimal("150") * Decimal("0.0003"))  # 0.045 -> 0.05 (HALF_EVEN would give 0.04)
        b2 = _q2(Decimal("150") * Decimal("0.0103"))  # 1.545 -> 1.55 (HALF_EVEN would give 1.54)
        check("PROMO-05", "promotion", "NEGATIVE_CONTROL", "round_half_up_vs_bankers_boundary",
              ("0.05", "1.55"), (str(b1), str(b2)),
              rounding_rule="ROUND_HALF_UP_2DP",
              source_inputs={"case_1": "150*0.0003=0.045", "case_2": "150*0.0103=1.545"},
              evidence_ref="independent Decimal ROUND_HALF_UP oracle")

        raw_promo_ok = (
            int(conn.execute(text("SELECT count(*) FROM promotion.campaign WHERE world_version=:w"), {"w": wv}).scalar_one()) > 0
            and int(conn.execute(text("SELECT count(*) FROM promotion.historical_performance WHERE world_version=:w"), {"w": wv}).scalar_one()) > 0
            and int(conn.execute(text("SELECT count(*) FROM promotion.response_evidence WHERE world_version=:w"), {"w": wv}).scalar_one()) > 0
        )
        check("PROMO-06", "promotion", "POPULATION", "raw_promotion_fixtures_present", True, raw_promo_ok,
              evidence_ref="promotion.campaign, historical_performance, response_evidence")

        # ==================== 7. EVENTS & PROJECTIONS (Catches N08, N09) ====================
        inv_proj_total = int(conn.execute(text("SELECT count(*) FROM events.inventory_evidence_projection")).scalar_one())
        inv_proj_valid = int(conn.execute(text("""
            SELECT count(*)
            FROM events.inventory_evidence_projection p
            JOIN events.outbox o ON o.event_id = p.event_id
            JOIN events.consumer_receipt r ON r.event_id = p.event_id AND r.consumer_id = p.consumer_id
            WHERE p.consumer_id = 'inventory.evidence_projection.v1'
              AND o.event_type = p.event_type
              AND o.event_type IN ('inventory.snapshot.created.v1','inventory.receipt.recorded.v1','inventory.reservation.changed.v1')
        """)).scalar_one())
        check("EVT-01", "events", "REFERENTIAL_INTEGRITY", "inventory_projections_linked_to_matching_events_and_receipts",
              {"rows_gt_0": True, "mismatched": 0},
              {"rows_gt_0": inv_proj_total > 0, "mismatched": inv_proj_total - inv_proj_valid},
              evidence_ref=f"events.inventory_evidence_projection (total={inv_proj_total}, valid={inv_proj_valid})")

        rec_proj_total = int(conn.execute(text("SELECT count(*) FROM events.recommendation_projection")).scalar_one())
        rec_proj_valid = int(conn.execute(text("""
            SELECT count(*)
            FROM events.recommendation_projection p
            JOIN events.outbox o ON o.event_id = p.event_id
            JOIN events.consumer_receipt r ON r.event_id = p.event_id AND r.consumer_id = p.consumer_id
            WHERE p.consumer_id = 'commercial.recommendation_projection.v1'
              AND o.event_type = 'competitive.recommendation.created.v1'
        """)).scalar_one())
        check("EVT-02", "events", "REFERENTIAL_INTEGRITY", "recommendation_projections_linked_to_matching_events_and_receipts",
              {"rows_gt_0": True, "mismatched": 0},
              {"rows_gt_0": rec_proj_total > 0, "mismatched": rec_proj_total - rec_proj_valid},
              evidence_ref=f"events.recommendation_projection (total={rec_proj_total}, valid={rec_proj_valid})")

        # Catches N09: every admin_requeue_log row MUST have a genuine DEAD_LETTERED attempt + SUCCEEDED replay!
        req_total = int(conn.execute(text("SELECT count(*) FROM events.admin_requeue_log")).scalar_one())
        req_valid = int(conn.execute(text("""
            SELECT count(*)
            FROM events.admin_requeue_log l
            WHERE l.previous_status = 'DEAD_LETTER'
              AND length(trim(l.operator_id)) > 0
              AND length(trim(l.reason)) >= 3
              AND EXISTS (
                  SELECT 1 FROM events.delivery_attempt da
                  WHERE da.delivery_id = l.delivery_id AND da.outcome = 'DEAD_LETTERED'
              )
              AND EXISTS (
                  SELECT 1 FROM events.consumer_receipt cr
                  WHERE cr.delivery_id = l.delivery_id AND cr.event_id = l.event_id AND cr.consumer_id = l.consumer_id
              )
        """)).scalar_one())
        check("EVT-03", "events", "LIFECYCLE_RECONCILIATION", "admin_requeue_log_has_real_dead_letter_and_recovery_lifecycle",
              {"rows_gt_0": True, "invalid_requeue_rows": 0},
              {"rows_gt_0": req_total > 0, "invalid_requeue_rows": req_total - req_valid},
              evidence_ref=f"events.admin_requeue_log (total={req_total}, valid={req_valid})")

        # ==================== 8. AUDIT CHAIN ====================
        chain = audit.verify_chain(conn)
        check("AUDIT-01", "audit", "STRUCTURAL_INTEGRITY", "hash_chain_valid", True, bool(chain["valid"]),
              evidence_ref=f"rows={chain['rows']}")
        check("AUDIT-02", "audit", "POPULATION", "audit_rows_positive", True, int(chain["rows"]) > 0,
              evidence_ref="audit.log")

    eng.dispose()
    passed = sum(1 for a in assertions if a["status"] == "PASS")
    failed = sum(1 for a in assertions if a["status"] == "FAIL")
    return {
        "runner": "scripts/verify_business_reconciliation.py",
        "version": "R3B.2V3-B",
        "database_label": label,
        "all_passed": failed == 0,
        "total_assertions": len(assertions),
        "passed": passed,
        "failed": failed,
        "assertions": assertions,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db-url", required=True)
    ap.add_argument("--label", default="database")
    ap.add_argument("--output", required=True)
    args = ap.parse_args()
    res = run_reconciliation(args.db_url, label=args.label)
    res["command"] = redact_argv(sys.argv)
    Path(args.output).write_text(json.dumps(res, indent=2), encoding="utf-8")
    print(f"RECON [{args.label}]: {res['passed']}/{res['total_assertions']} PASS (all_passed={res['all_passed']})")
    return 0 if res["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
