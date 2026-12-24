"""Pure lead-time demand & forward inventory risk engine (Phase 2C-5).

Reuses `compute_atp` from `engines/inventory.py` and preserves:
- Raw ATP (never clamped silently — preserves shortage information!)
- Explicit within-day inbound event ordering (`BEFORE_DEMAND` vs `AFTER_DEMAND`)
- Provisional inbound eligibility (`DELAYED` shipments excluded until reconfirmed)
- Unknown carrying cost when cost input is absent (`None`, never fabricated £0)
"""
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
from typing import Literal

import numpy as np

from contracts.forecasting import (
    CalibrationScope,
    ForecastStatus,
    InventoryRiskAssessment,
    LeadTimeDemandEstimate,
    OverstockClassification,
    QuantileEstimate,
    RiskClassification,
    StockPathPoint,
)
from engines.forecasting.uncertainty import generate_residual_demand_paths, simulate_cumulative_demand_paths
from engines.inventory import compute_atp

RISK_ENGINE_VERSION = "inv-risk@2.0.0"
ELIGIBLE_INBOUND_STATUSES = frozenset({"CONFIRMED", "IN_TRANSIT", "PARTIALLY_RECEIVED"})


def _q4(val: float | Decimal) -> Decimal:
    return Decimal(str(round(float(val), 4))).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


def _q2(val: float | Decimal) -> Decimal:
    return Decimal(str(round(float(val), 2))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _fp(payload: dict[str, object]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def estimate_lead_time_demand(
    *,
    sku: str,
    location_id: str,
    world_version: str,
    scenario_id: str = "baseline",
    origin_date: date,
    lead_time_days: int,
    daily_point_forecasts: np.ndarray,
    residual_series: np.ndarray,
    n_samples: int = 500,
    seed: int = 42,
    min_residuals: int = 14,
) -> LeadTimeDemandEstimate:
    """Estimate deterministic or simulated cumulative demand over [1 .. lead_time_days]."""
    if lead_time_days < 1:
        raise ValueError("lead_time_days must be >= 1")
    pf = np.asarray(daily_point_forecasts, dtype=np.float64)
    if pf.size < lead_time_days:
        zero_q = QuantileEstimate(
            p10=Decimal("0"), p25=Decimal("0"), p50=Decimal("0"),
            p75=Decimal("0"), p90=Decimal("0"), p95=Decimal("0"),
            calibration_scope=CalibrationScope.INSUFFICIENT,
        )
        return LeadTimeDemandEstimate(
            sku=sku, location_id=location_id, world_version=world_version,
            scenario_id=scenario_id, origin_date=origin_date, lead_time_days=lead_time_days,
            expected_demand=Decimal("0"), std_demand=Decimal("0"), quantiles=zero_q,
            status=ForecastStatus.INSUFFICIENT_FORECAST_HORIZON,
            reason_codes=("INSUFFICIENT_FORECAST_HORIZON",),
        )
    lt_pf = pf[:lead_time_days]
    expected = float(np.sum(lt_pf))
    totals, qe, err = simulate_cumulative_demand_paths(
        lt_pf, residual_series, n_samples=n_samples, seed=seed, min_residuals=min_residuals,
    )
    if err is not None or totals is None or qe is None:
        fallback_q = QuantileEstimate(
            p10=_q4(expected), p25=_q4(expected), p50=_q4(expected),
            p75=_q4(expected), p90=_q4(expected), p95=_q4(expected),
            calibration_scope=CalibrationScope.INSUFFICIENT,
            warnings=(err or "INSUFFICIENT_CALIBRATION_DATA",),
        )
        return LeadTimeDemandEstimate(
            sku=sku, location_id=location_id, world_version=world_version,
            scenario_id=scenario_id, origin_date=origin_date, lead_time_days=lead_time_days,
            expected_demand=_q4(expected), std_demand=Decimal("0"), quantiles=fallback_q,
            status=ForecastStatus.INSUFFICIENT_CALIBRATION_DATA,
            reason_codes=(err or "INSUFFICIENT_CALIBRATION_DATA",),
        )
    return LeadTimeDemandEstimate(
        sku=sku, location_id=location_id, world_version=world_version,
        scenario_id=scenario_id, origin_date=origin_date, lead_time_days=lead_time_days,
        expected_demand=_q4(float(np.mean(totals))),
        std_demand=_q4(float(np.std(totals, ddof=1)) if totals.size > 1 else 0.0),
        quantiles=qe,
        status=ForecastStatus.ESTIMATE,
    )


def simulate_stock_path(
    *,
    opening_raw_atp: int,
    origin_date: date,
    daily_demand: np.ndarray,
    inbound_by_day: dict[int, int] | None = None,
    inbound_event_order: Literal["BEFORE_DEMAND", "AFTER_DEMAND"] = "BEFORE_DEMAND",
) -> tuple[list[StockPathPoint], float, int, date | None]:
    """Simulate a single deterministic forward stock path with explicit within-day ordering.

    Returns `(path_points, total_lost_units, shortage_days, earliest_stockout_date)`.
    """
    inbound = inbound_by_day or {}
    phys_bal = max(0.0, float(opening_raw_atp))
    net_pos = float(opening_raw_atp)
    total_lost = 0.0
    shortage_days = 0
    earliest_so: date | None = None
    points: list[StockPathPoint] = []

    for idx in range(daily_demand.size):
        day_offset = idx + 1
        d = origin_date + timedelta(days=day_offset)
        opening = net_pos
        inc = float(inbound.get(day_offset, 0))
        dem = max(0.0, float(daily_demand[idx]))

        if inbound_event_order == "BEFORE_DEMAND":
            avail_phys = phys_bal + inc
            fulfilled = min(avail_phys, dem)
            lost = dem - fulfilled
            phys_bal = avail_phys - fulfilled
            net_pos = net_pos + inc - dem
        else:
            fulfilled = min(phys_bal, dem)
            lost = dem - fulfilled
            phys_bal = phys_bal - fulfilled + inc
            net_pos = net_pos - dem + inc

        if lost > 0.0:
            total_lost += lost
            shortage_days += 1
            if earliest_so is None:
                earliest_so = d

        points.append(StockPathPoint(
            day_offset=day_offset,
            target_date=d,
            opening_available=_q4(opening),
            inbound_qty=_q4(inc),
            expected_demand=_q4(dem),
            closing_raw_atp=_q4(net_pos),
            expected_lost_units=_q4(lost),
        ))

    return points, total_lost, shortage_days, earliest_so


def assess_inventory_risk(
    *,
    world_version: str,
    scenario_id: str = "baseline",
    sku: str,
    location_id: str,
    origin_date: date,
    opening_physical_stock: int,
    opening_active_reservations: int = 0,
    unavailable_stock: int = 0,
    daily_point_forecasts: np.ndarray,
    residual_series: np.ndarray | None = None,
    inbound_schedule: list[dict[str, object]] | None = None,
    lead_time_days: int = 3,
    review_horizon_days: int = 14,
    inbound_event_order: Literal["BEFORE_DEMAND", "AFTER_DEMAND"] = "BEFORE_DEMAND",
    overstock_dos_threshold: float = 28.0,
    elevated_dos_threshold: float = 21.0,
    daily_carrying_cost_per_unit: Decimal | None = None,
    policy_version: str = "inventory_risk@1.0.0",
    n_samples: int = 200,
    seed: int = 42,
) -> InventoryRiskAssessment:
    """Assess stockout & overstock risk using accepted `compute_atp()` semantics."""
    atp = compute_atp(
        on_hand=opening_physical_stock,
        active_reservations=opening_active_reservations,
        unavailable_stock=unavailable_stock,
    )
    opening_raw = atp.raw_atp

    inbound_by_day: dict[int, int] = {}
    included_qty = 0
    excluded_delayed = 0
    for s in inbound_schedule or []:
        st = str(s.get("status", ""))
        qty = int(s.get("outstanding_qty", 0))
        day_off = int(s.get("day_offset", 0))
        if st == "DELAYED":
            excluded_delayed += qty
            continue
        if st in ELIGIBLE_INBOUND_STATUSES and 1 <= day_off <= review_horizon_days and qty > 0:
            inbound_by_day[day_off] = inbound_by_day.get(day_off, 0) + qty
            included_qty += qty

    pf = np.asarray(daily_point_forecasts, dtype=np.float64)
    res_arr = np.asarray(residual_series, dtype=np.float64) if residual_series is not None else np.array([], dtype=np.float64)
    res_finite = res_arr[np.isfinite(res_arr)]
    res_hash = hashlib.sha256(np.round(res_finite, 6).tobytes()).hexdigest() if res_finite.size > 0 else "none"
    ev_fp = _fp({
        "fp_version": "inv-risk-fp@2.0.0",
        "wv": world_version, "sc": scenario_id, "sku": sku, "loc": location_id,
        "origin": origin_date.isoformat(), "on_hand": opening_physical_stock,
        "res": opening_active_reservations, "unavail": unavailable_stock,
        "inbound_schedule": sorted(
            [
                {"status": str(s.get("status", "")), "qty": int(s.get("outstanding_qty", 0)), "day": int(s.get("day_offset", 0))}
                for s in (inbound_schedule or [])
            ],
            key=lambda x: (x["day"], x["status"], x["qty"]),
        ),
        "pf_path": [round(float(x), 6) for x in pf.tolist()],
        "res_count": int(res_finite.size),
        "res_hash": res_hash,
        "lt": lead_time_days, "h": review_horizon_days, "order": inbound_event_order,
        "over_dos": overstock_dos_threshold, "elev_dos": elevated_dos_threshold,
        "carrying_cost": str(daily_carrying_cost_per_unit) if daily_carrying_cost_per_unit is not None else None,
        "n_samples": n_samples, "seed": seed,
        "policy_version": policy_version, "calculation_version": RISK_ENGINE_VERSION,
    })

    if pf.size < review_horizon_days:
        return InventoryRiskAssessment(
            world_version=world_version, scenario_id=scenario_id, sku=sku,
            location_id=location_id, origin_date=origin_date,
            review_horizon_days=review_horizon_days, lead_time_days=lead_time_days,
            opening_physical_stock=opening_physical_stock,
            opening_active_reservations=opening_active_reservations,
            opening_raw_atp=opening_raw,
            inbound_included_qty=included_qty,
            inbound_excluded_delayed_qty=excluded_delayed,
            stockout_prob_before_replenishment=Decimal("0"),
            stockout_prob_in_horizon=Decimal("0"),
            shortage_prob_horizon_end=Decimal("0"),
            expected_lost_units=Decimal("0"),
            expected_shortage_days=Decimal("0"),
            expected_ending_inventory=Decimal(str(opening_raw)),
            overstock_prob=Decimal("0"),
            expected_excess_units=Decimal("0"),
            risk_classification=RiskClassification.INSUFFICIENT_EVIDENCE,
            overstock_classification=OverstockClassification.INSUFFICIENT_EVIDENCE,
            status=ForecastStatus.INSUFFICIENT_FORECAST_HORIZON,
            policy_version=policy_version,
            calculation_version=RISK_ENGINE_VERSION,
            evidence_fingerprint=ev_fp,
            reason_codes=("INSUFFICIENT_FORECAST_HORIZON",),
        )

    h_pf = pf[:review_horizon_days]
    det_path, det_lost, det_so_days, det_earliest = simulate_stock_path(
        opening_raw_atp=opening_raw, origin_date=origin_date,
        daily_demand=h_pf, inbound_by_day=inbound_by_day,
        inbound_event_order=inbound_event_order,
    )

    # Helper to compute closing physical inventory per day from StockPathPoint (never negative!)
    def _closing_phys_from_pts(pts: list[StockPathPoint], start_phys: int) -> tuple[float, float]:
        phys = max(0.0, float(start_phys))
        phys_sum = 0.0
        for p in pts:
            inc = float(p.inbound_qty)
            dem = float(p.expected_demand)
            lost = float(p.expected_lost_units)
            fulfilled = max(0.0, dem - lost)
            phys = max(0.0, phys + inc - fulfilled)
            phys_sum += phys
        return phys, phys_sum / max(1, len(pts))

    # Shared moving-block residual bootstrap path generator (Phase 2D-0 unification)
    sim_paths, sim_err = generate_residual_demand_paths(
        h_pf, res_finite, n_samples=n_samples, block_length=7, seed=seed, min_residuals=14,
    )
    reason_codes: list[str] = []
    avg_daily = max(0.0001, float(np.mean(h_pf)))
    overstock_units_cap = avg_daily * overstock_dos_threshold

    if sim_err is None and sim_paths is not None:
        so_before_lt = 0
        so_in_h = 0
        shortage_end = 0
        overstock_hits = 0
        lost_list: list[float] = []
        so_days_list: list[int] = []
        ending_phys_list: list[float] = []
        avg_phys_list: list[float] = []
        excess_list: list[float] = []

        for s_idx in range(sim_paths.shape[0]):
            sim_dem = sim_paths[s_idx, :]
            p_pts, lost_u, so_d, so_dt = simulate_stock_path(
                opening_raw_atp=opening_raw, origin_date=origin_date,
                daily_demand=sim_dem, inbound_by_day=inbound_by_day,
                inbound_event_order=inbound_event_order,
            )
            if so_dt is not None and (so_dt - origin_date).days <= lead_time_days:
                so_before_lt += 1
            if lost_u > 0.0:
                so_in_h += 1
            if float(p_pts[-1].expected_lost_units) > 0.0:
                shortage_end += 1
            end_phys, avg_phys = _closing_phys_from_pts(p_pts, opening_raw)
            if end_phys > overstock_units_cap:
                overstock_hits += 1
                excess_list.append(end_phys - overstock_units_cap)
            else:
                excess_list.append(0.0)
            lost_list.append(lost_u)
            so_days_list.append(so_d)
            ending_phys_list.append(end_phys)
            avg_phys_list.append(avg_phys)

        p_before = so_before_lt / n_samples
        p_in_h = so_in_h / n_samples
        p_end = shortage_end / n_samples
        p_over = overstock_hits / n_samples
        exp_lost = float(np.mean(lost_list))
        exp_so_days = float(np.mean(so_days_list))
        exp_end = float(np.mean(ending_phys_list))
        exp_avg_phys = float(np.mean(avg_phys_list))
        exp_excess = float(np.mean(excess_list))
    else:
        reason_codes.append("DETERMINISTIC_RISK_NO_CALIBRATION_RESIDUALS")
        p_before = 1.0 if (det_earliest is not None and (det_earliest - origin_date).days <= lead_time_days) else 0.0
        p_in_h = 1.0 if det_lost > 0.0 else 0.0
        exp_end, exp_avg_phys = _closing_phys_from_pts(det_path, opening_raw)
        p_end = 1.0 if float(det_path[-1].expected_lost_units) > 0.0 else 0.0
        p_over = 1.0 if exp_end > overstock_units_cap else 0.0
        exp_lost = det_lost
        exp_so_days = float(det_so_days)
        exp_excess = max(0.0, exp_end - overstock_units_cap)

    total_dem = float(np.sum(h_pf))
    fill_rate = _q4(max(0.0, min(1.0, 1.0 - exp_lost / total_dem))) if total_dem > 0 else None
    dos = _q2(max(0.0, exp_end) / avg_daily) if float(np.mean(h_pf)) > 0 else None

    if p_in_h >= 0.50:
        r_cls = RiskClassification.CRITICAL
    elif p_in_h >= 0.25:
        r_cls = RiskClassification.HIGH
    elif p_in_h >= 0.10:
        r_cls = RiskClassification.MODERATE
    else:
        r_cls = RiskClassification.LOW

    if dos is not None and float(dos) >= overstock_dos_threshold:
        o_cls = OverstockClassification.OVERSTOCK
    elif dos is not None and float(dos) >= elevated_dos_threshold:
        o_cls = OverstockClassification.ELEVATED
    else:
        o_cls = OverstockClassification.NORMAL

    # Carrying cost uses average physical inventory exposure over the horizon (Phase 2D-0 fix)
    carrying_cost = (
        _q2(max(0.0, exp_avg_phys) * float(daily_carrying_cost_per_unit) * review_horizon_days)
        if daily_carrying_cost_per_unit is not None
        else None
    )

    return InventoryRiskAssessment(
        world_version=world_version,
        scenario_id=scenario_id,
        sku=sku,
        location_id=location_id,
        origin_date=origin_date,
        review_horizon_days=review_horizon_days,
        lead_time_days=lead_time_days,
        opening_physical_stock=opening_physical_stock,
        opening_active_reservations=opening_active_reservations,
        opening_raw_atp=opening_raw,
        inbound_included_qty=included_qty,
        inbound_excluded_delayed_qty=excluded_delayed,
        stockout_prob_before_replenishment=_q4(p_before),
        stockout_prob_in_horizon=_q4(p_in_h),
        shortage_prob_horizon_end=_q4(p_end),
        expected_lost_units=_q4(exp_lost),
        expected_shortage_days=_q4(exp_so_days),
        earliest_stockout_date=det_earliest,
        expected_fill_rate=fill_rate,
        expected_ending_inventory=_q4(exp_end),
        overstock_prob=_q4(p_over),
        expected_excess_units=_q4(exp_excess),
        days_of_supply=dos,
        projected_carrying_cost=carrying_cost,
        risk_classification=r_cls,
        overstock_classification=o_cls,
        status=ForecastStatus.ESTIMATE,
        policy_version=policy_version,
        calculation_version=RISK_ENGINE_VERSION,
        evidence_fingerprint=ev_fp,
        stock_path=tuple(det_path),
        reason_codes=tuple(reason_codes),
    )
