"""PostgreSQL-backed evidence acquisition for the Commercial Decision Agent (Phase 3-R6).

Rules:
- Never imports other agents or `mockworld`.
- Never uses unscoped `ORDER BY created_at DESC LIMIT 1`.
- Never drops transfer lines while retaining orphaned `transfer_qty > 0`.
- Never uses `stock_feasible` as `arrives_in_time` (uses dated ETA vs demand deadline).
- Resolves donor stock via the shared ledger-then-snapshot hierarchy, subtracting active
  reservations and active planning commitments (excluding the current plan itself).
- Resolves daily forecasts by store BEFORE summing so `sum(location_demand) == hold_demand`.
- Never treats missing forecast or sales rows as observed zero.
"""
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
import json
from uuid import UUID

from sqlalchemy import Connection, text


from infra.planning_evidence import (
    business_cutoff, _round_units, _resolve_location_stock_and_holds,
    resolve_eligible_forecast_window,
)


@dataclass(frozen=True)
class CommercialEvidence:
    found: bool
    sku: str
    category: str | None
    world_version: str
    scenario_id: str
    location_scope: str
    origin_date: date
    current_price: Decimal | None
    match_price: Decimal | None
    unit_cost: Decimal | None
    hold_demand: int | None
    match_demand: int | None
    available_inventory: int | None
    transfer_qty: int
    transfer_cost_low: Decimal | None
    transfer_cost_high: Decimal | None
    competitive_ref_id: UUID | None
    inventory_ref_id: UUID | None
    commodity_ref_id: UUID | None = None
    projected_unit_cost: Decimal | None = None
    forecast_source: str = "TRAILING_7D_FALLBACK"
    forecast_run_id: UUID | None = None
    location_stock: dict[str, int] | None = None
    location_demand: dict[str, int] | None = None
    match_location_demand: dict[str, int] | None = None
    demand_basis: str = "MISSING_DEMAND_EVIDENCE"
    forecast_fallback_stores: tuple[str, ...] = ()
    forecast_missing_periods: dict[str, int] | None = None
    forecast_coverage_by_store: dict[str, dict[str, object]] | None = None
    price_response_basis: str = "CONSTANT_DEMAND_NO_ELASTICITY_DIAGNOSTIC"
    demand_deadline: date | None = None
    transfer_lines: list[tuple[str, str, int, bool]] | None = None
    transfer_evidence: list[dict[str, object]] | None = None
    tracked_eta_revisions: dict[str, str] | None = None
    evidence_issues: tuple[str, ...] = ()
    evidence_origin: str = "POSTGRESQL"
    missing_reasons: tuple[str, ...] = ()
    competitive_source: dict[str, object] | None = None
    inventory_source: dict[str, object] | None = None
    commodity_source: dict[str, object] | None = None
    commodity_recommendation_source: dict[str, object] | None = None
    promotion_ref_id: UUID | None = None
    promotion_source: dict[str, object] | None = None


def evidence_to_commercial_kwargs(ev: CommercialEvidence) -> dict:
    """Shared validated adapter converting CommercialEvidence to run_commercial_agent kwargs."""
    return {
        "sku": ev.sku,
        "category": ev.category,
        "world_version": ev.world_version,
        "scenario_id": ev.scenario_id,
        "location_scope": ev.location_scope,
        "origin_date": ev.origin_date,
        "current_price": ev.current_price,
        "match_price": ev.match_price,
        "unit_cost": ev.unit_cost,
        "hold_demand": ev.hold_demand if ev.hold_demand is not None else 0,
        "match_demand": ev.match_demand if ev.match_demand is not None else 0,
        "available_inventory": ev.available_inventory,
        "transfer_qty": ev.transfer_qty,
        "transfer_cost_low": ev.transfer_cost_low,
        "transfer_cost_high": ev.transfer_cost_high,
        "competitive_ref_id": ev.competitive_ref_id,
        "inventory_ref_id": ev.inventory_ref_id,
        "commodity_ref_id": ev.commodity_ref_id,
        "projected_unit_cost": ev.projected_unit_cost,
        "forecast_source": ev.forecast_source,
        "forecast_run_id": ev.forecast_run_id,
        "location_stock": ev.location_stock,
        "location_demand": ev.location_demand,
        "match_location_demand": ev.match_location_demand,
        "demand_basis": ev.demand_basis,
        "forecast_fallback_stores": ev.forecast_fallback_stores,
        "forecast_missing_periods": ev.forecast_missing_periods,
        "forecast_coverage_by_store": ev.forecast_coverage_by_store,
        "price_response_basis": ev.price_response_basis,
        "demand_deadline": ev.demand_deadline,
        "transfer_lines": ev.transfer_lines,
        "transfer_evidence": ev.transfer_evidence,
        "tracked_eta_revisions": ev.tracked_eta_revisions,
        "evidence_issues": ev.evidence_issues,
        "evidence_origin": ev.evidence_origin,
        "competitive_source": ev.competitive_source,
        "inventory_source": ev.inventory_source,
        "commodity_source": ev.commodity_source,
        "commodity_recommendation_source": ev.commodity_recommendation_source,
        "promotion_ref_id": ev.promotion_ref_id,
        "promotion_source": ev.promotion_source,
    }


def _iso_or_none(val: object) -> str | None:
    if val is None:
        return None
    if hasattr(val, "isoformat"):
        return val.isoformat()
    return str(val)


def _str_or_none(val: object) -> str | None:
    return None if val is None else str(val)


def _extract_competitive_source(comp_row: dict | object) -> dict[str, object]:
    """Extract frozen provenance metadata from a `recs.recommendation` row."""
    sc = comp_row["scope"]
    if isinstance(sc, str):
        sc = json.loads(sc)
    sc_dict = sc if isinstance(sc, dict) else {}

    prop = comp_row["proposal"]
    if isinstance(prop, str):
        prop = json.loads(prop)
    prop_dict = prop if isinstance(prop, dict) else {}

    raw_ev = comp_row.get("evidence")
    if isinstance(raw_ev, str):
        try:
            raw_ev = json.loads(raw_ev)
        except Exception:
            raw_ev = None
    ev_malformed = raw_ev is not None and not isinstance(raw_ev, list)
    ev_refs: list[dict[str, object]] = []
    if isinstance(raw_ev, list):
        for item in raw_ev:
            if isinstance(item, dict):
                ev_refs.append({
                    k: item.get(k)
                    for k in ("kind", "label", "source", "table", "as_of", "ref", "detail", "value")
                    if k in item
                })

    chk = (
        comp_row.get("content_checksum")
        or comp_row.get("recommendation_evidence_fingerprint")
        or comp_row.get("data_fingerprint")
    )
    return {
        "source_record_id": str(comp_row["id"]),
        "source_table": "recs.recommendation",
        "source_status": str(comp_row["status"]),
        "source_checksum_or_fingerprint": _str_or_none(chk),
        "content_checksum": _str_or_none(comp_row.get("content_checksum")),
        "evidence_fingerprint": _str_or_none(comp_row.get("recommendation_evidence_fingerprint")),
        "source_observed_at": _iso_or_none(comp_row.get("as_of_date")),
        "expires_at": _iso_or_none(comp_row.get("expires_at")),
        "created_at": _iso_or_none(comp_row.get("created_at")),
        "data_snapshot_id": _str_or_none(comp_row.get("data_snapshot_id")),
        "action_type": _str_or_none(comp_row.get("action_type")),
        "competitor_id": _str_or_none(sc_dict.get("competitor") or sc_dict.get("competitor_id")),
        "scope_name": _str_or_none(sc_dict.get("name")),
        "our_pack": _str_or_none(prop_dict.get("our_pack") or sc_dict.get("our_pack")),
        "competitor_pack": _str_or_none(prop_dict.get("competitor_pack") or sc_dict.get("competitor_pack")),
        "current_price": _str_or_none(prop_dict.get("current_price")),
        "competitor_price": _str_or_none(prop_dict.get("competitor_price")),
        "proposed_price": _str_or_none(prop_dict.get("new_price") or prop_dict.get("proposed_price")),
        "gap_pct": _str_or_none(prop_dict.get("gap_pct")),
        "persistent_days": prop_dict.get("persistent_days"),
        "recommended_option": _str_or_none(prop_dict.get("recommended_option")),
        "rationale": comp_row.get("narrative") if isinstance(comp_row.get("narrative"), str) else None,
        "evidence_refs": ev_refs,
        "evidence_malformed": ev_malformed,
    }


def _extract_inventory_source(anchor_row: dict | object) -> dict[str, object]:
    """Extract frozen provenance metadata from an `inventory.recommendation` row."""
    return {
        "source_record_id": str(anchor_row["recommendation_id"]),
        "source_table": "inventory.recommendation",
        "source_status": str(anchor_row["status"]),
        "source_checksum_or_fingerprint": _str_or_none(anchor_row.get("evidence_fingerprint")),
        "content_checksum": _str_or_none(anchor_row.get("content_checksum")),
        "source_observed_at": _iso_or_none(anchor_row.get("origin_date")),
        "expires_at": _iso_or_none(anchor_row.get("expires_at")),
        "created_at": _iso_or_none(anchor_row.get("created_at")),
        "run_id": _str_or_none(anchor_row.get("run_id")),
        "agent_version": _str_or_none(anchor_row.get("agent_version")),
        "action_type": _str_or_none(anchor_row.get("action_type")),
        "proposed_qty": int(anchor_row["proposed_qty"]) if anchor_row.get("proposed_qty") is not None else None,
        "residual_shortage_qty": (
            int(anchor_row["residual_shortage_qty"])
            if anchor_row.get("residual_shortage_qty") is not None
            else None
        ),
        "case_pack_qty": int(anchor_row["case_pack_qty"]) if anchor_row.get("case_pack_qty") is not None else None,
        "stock_feasible": bool(anchor_row["stock_feasible"]) if anchor_row.get("stock_feasible") is not None else None,
        "risk_classification": _str_or_none(anchor_row.get("risk_classification")),
        "financial_status": _str_or_none(anchor_row.get("financial_status")),
        "source_location_id": _str_or_none(anchor_row.get("source_location_id")),
        "destination_location_id": _str_or_none(anchor_row.get("destination_location_id")),
        "explanation": anchor_row.get("explanation") if isinstance(anchor_row.get("explanation"), str) else None,
    }


def _extract_commodity_source(comm_row: dict | object) -> dict[str, object]:
    """Extract frozen provenance metadata from a `commodity.cost_estimate` row."""
    raw_codes = comm_row.get("reason_codes")
    return {
        "source_record_id": str(comm_row["estimate_id"]),
        "source_table": "commodity.cost_estimate",
        "source_status": str(comm_row["cost_status"]),
        "source_checksum_or_fingerprint": _str_or_none(comm_row.get("evidence_fingerprint")),
        "source_observed_at": _iso_or_none(comm_row.get("as_of_date")),
        "created_at": _iso_or_none(comm_row.get("created_at")),
        "commodity_id": _str_or_none(comm_row.get("commodity_id")),
        "previous_unit_cost": _str_or_none(comm_row.get("previous_unit_cost")),
        "projected_unit_cost": _str_or_none(comm_row.get("projected_unit_cost")),
        "effective_saving_per_unit": _str_or_none(comm_row.get("effective_saving_per_unit")),
        "cost_change_pct": _str_or_none(comm_row.get("cost_change_pct")),
        "supplier_pass_through": _str_or_none(comm_row.get("supplier_pass_through")),
        "earliest_applicable_date": _iso_or_none(comm_row.get("earliest_applicable_date")),
        "reason_codes": [str(c) for c in raw_codes] if isinstance(raw_codes, (list, tuple)) else [],
    }


def _extract_commodity_recommendation_source(rec_row: dict | object) -> dict[str, object]:
    """Extract frozen provenance metadata from a distinct `commodity.recommendation` row."""
    raw_quotes = rec_row.get("source_quote_ids")
    return {
        "source_record_id": str(rec_row["recommendation_id"]),
        "source_table": "commodity.recommendation",
        "source_status": str(rec_row["status"]),
        "source_checksum_or_fingerprint": _str_or_none(rec_row.get("content_checksum")),
        "evidence_fingerprint": _str_or_none(rec_row.get("evidence_fingerprint")),
        "source_observed_at": _iso_or_none(rec_row.get("business_date")),
        "knowledge_cutoff": _iso_or_none(rec_row.get("knowledge_cutoff")),
        "created_at": _iso_or_none(rec_row.get("created_at")),
        "commodity_id": _str_or_none(rec_row.get("commodity_id")),
        "recommended_action": _str_or_none(rec_row.get("recommended_action")),
        "risk_classification": _str_or_none(rec_row.get("risk_classification")),
        "evidence_quality": _str_or_none(rec_row.get("evidence_quality")),
        "source_quote_ids": [str(q) for q in raw_quotes] if isinstance(raw_quotes, (list, tuple)) else [],
        "rationale": rec_row.get("explanation") if isinstance(rec_row.get("explanation"), str) else None,
    }


def _extract_promotion_source(promo_row: dict | object) -> dict[str, object]:
    """Extract frozen provenance and persisted economics from a `promotion.recommendation` row."""
    raw_alts = promo_row.get("alternatives_json")
    if isinstance(raw_alts, str):
        try:
            raw_alts = json.loads(raw_alts)
        except Exception:
            raw_alts = []
    alts = raw_alts if isinstance(raw_alts, list) else []
    selected = next(
        (a for a in alts if isinstance(a, dict) and a.get("is_selected")),
        alts[0] if (alts and isinstance(alts[0], dict)) else None,
    )
    econ = selected.get("economics") if isinstance(selected, dict) and isinstance(selected.get("economics"), dict) else {}
    raw_funding = selected.get("funding") if isinstance(selected, dict) and isinstance(selected.get("funding"), dict) else {}
    return {
        "source_record_id": str(promo_row["recommendation_id"]),
        "source_table": "promotion.recommendation",
        "source_status": str(promo_row["status"]),
        "campaign_ref": _str_or_none(promo_row.get("campaign_ref")),
        "campaign_revision": int(promo_row["campaign_revision"]) if promo_row.get("campaign_revision") is not None else None,
        "action": _str_or_none(promo_row.get("action")),
        "currency": _str_or_none(promo_row.get("currency")),
        "store_scope": _str_or_none(promo_row.get("store_scope")),
        "window_start": _iso_or_none(promo_row.get("window_start")),
        "window_end": _iso_or_none(promo_row.get("window_end")),
        "business_date": _iso_or_none(promo_row.get("business_date")),
        "regular_price": _str_or_none(promo_row.get("regular_price")),
        "promo_price": _str_or_none(promo_row.get("recommended_promo_price")),
        "net_contribution": _str_or_none(promo_row.get("net_contribution")),
        "delta_vs_baseline": _str_or_none(promo_row.get("delta_vs_baseline")),
        "incremental_fixed_cost": _str_or_none(promo_row.get("incremental_fixed_cost")),
        "funding_applied": _str_or_none(promo_row.get("funding_applied")),
        "funding_per_unit": _str_or_none(raw_funding.get("per_unit_funding")),
        "funding_cap": _str_or_none(raw_funding.get("cap_amount")),
        "funding_verified": bool(raw_funding.get("verified", False)) if raw_funding else None,
        "funding_currency": _str_or_none(raw_funding.get("currency")),
        "available_stock_units": int(promo_row["available_stock_units"]) if promo_row.get("available_stock_units") is not None else None,
        "fulfilled_units": int(promo_row["fulfilled_units"]) if promo_row.get("fulfilled_units") is not None else None,
        "expected_demand_units": int(econ["expected_demand_units"]) if econ.get("expected_demand_units") is not None else None,
        "baseline_fulfilled_units": int(econ["baseline_fulfilled_units"]) if econ.get("baseline_fulfilled_units") is not None else None,
        "incremental_logistics_cost": _str_or_none(econ.get("incremental_logistics_cost")),
        "cannibalization_cost": _str_or_none(econ.get("cannibalization_cost")),
        "post_event_displacement_cost": _str_or_none(econ.get("post_event_displacement_cost")),
        "evidenced_halo_benefit": _str_or_none(econ.get("evidenced_halo_benefit")),
        "verified_funding_applied": _str_or_none(econ.get("verified_funding_applied")),
        "requires_escalation": bool(promo_row.get("requires_escalation", False)),
        "selected_candidate_id": _str_or_none(selected.get("candidate_id")) if isinstance(selected, dict) else None,
        "source_checksum_or_fingerprint": _str_or_none(promo_row.get("content_checksum")),
        "content_checksum": _str_or_none(promo_row.get("content_checksum")),
        "evidence_fingerprint": _str_or_none(promo_row.get("evidence_fingerprint")),
        "policy_digest": _str_or_none(promo_row.get("policy_digest")),
    }


def _resolve_transfer_plan_evidence(
    conn: Connection,
    *,
    sku: str,
    world_version: str,
    scenario_id: str,
    origin_date: date,
    location_scope: str,
    demand_deadline: date,
    inventory_ref_id: UUID | None,
    missing: list[str],
    issues: list[str],
) -> tuple[
    UUID | None,
    int,
    Decimal | None,
    Decimal | None,
    list[tuple[str, str, int, bool]] | None,
    list[dict[str, object]],
    dict[str, str],
    dict[str, int],
    dict[str, object] | None,
]:
    """Load and validate all lines of exactly one applicable Inventory Allocation plan."""
    anchor_row = None
    if inventory_ref_id is not None:
        anchor_row = conn.execute(text("""
            SELECT recommendation_id, run_id, agent_version, sku, world_version, scenario_id,
                   source_location_id, destination_location_id, origin_date, action_type,
                   proposed_qty, residual_shortage_qty, case_pack_qty, stock_feasible,
                   risk_classification, financial_status, status, explanation,
                   evidence_fingerprint, content_checksum, expires_at, created_at
            FROM inventory.recommendation
            WHERE recommendation_id = :iid
        """), {"iid": inventory_ref_id}).mappings().first()
        if anchor_row is None:
            issues.append(f"INVENTORY_REF_NOT_FOUND:{inventory_ref_id}")
            return None, 0, None, None, None, [], {}, {}, None
        if anchor_row["sku"] != sku or anchor_row["world_version"] != world_version or anchor_row["scenario_id"] != scenario_id:
            issues.append(f"INVENTORY_REF_SCOPE_MISMATCH:{inventory_ref_id}")
            return None, 0, None, None, None, [], {}, {}, None
        if anchor_row["origin_date"] > origin_date:
            issues.append(f"INVENTORY_REF_FUTURE_DATE:{anchor_row['origin_date']}>{origin_date}")
            return None, 0, None, None, None, [], {}, {}, None
        if anchor_row["status"] not in ("PENDING", "APPROVED"):
            issues.append(f"INVENTORY_REF_INELIGIBLE_STATUS:{anchor_row['status']}")
            return None, 0, None, None, None, [], {}, {}, None
        plan_run_id = UUID(str(anchor_row["run_id"]))
        resolved_inv_id: UUID | None = UUID(str(anchor_row["recommendation_id"]))
    else:
        loc_filter = ""
        params: dict[str, object] = {"sku": sku, "wv": world_version, "sc": scenario_id, "od": origin_date}
        if location_scope != "NATIONAL":
            loc_filter = "AND destination_location_id = :loc"
            params["loc"] = location_scope
        latest_run = conn.execute(text(f"""
            SELECT recommendation_id, run_id, agent_version, sku, world_version, scenario_id,
                   source_location_id, destination_location_id, origin_date, action_type,
                   proposed_qty, residual_shortage_qty, case_pack_qty, stock_feasible,
                   risk_classification, financial_status, status, explanation,
                   evidence_fingerprint, content_checksum, expires_at, created_at
            FROM inventory.recommendation
            WHERE sku = :sku AND world_version = :wv AND scenario_id = :sc
              AND origin_date <= :od AND status IN ('PENDING', 'APPROVED')
              {loc_filter}
            ORDER BY origin_date DESC, created_at DESC, run_id, recommendation_id
            LIMIT 1
        """), params).mappings().first()
        if latest_run is None:
            return None, 0, None, None, None, [], {}, {}, None
        anchor_row = latest_run
        plan_run_id = UUID(str(latest_run["run_id"]))
        resolved_inv_id = UUID(str(latest_run["recommendation_id"]))

    inventory_source = _extract_inventory_source(anchor_row)

    loc_filter = ""
    plan_params: dict[str, object] = {
        "run_id": plan_run_id, "sku": sku, "wv": world_version, "sc": scenario_id, "od": origin_date,
    }
    if location_scope != "NATIONAL":
        loc_filter = "AND destination_location_id = :loc"
        plan_params["loc"] = location_scope

    plan_rows = conn.execute(text(f"""
        SELECT recommendation_id, run_id, source_location_id, destination_location_id,
               origin_date, action_type, proposed_qty, case_pack_qty, status, impact
        FROM inventory.recommendation
        WHERE run_id = :run_id AND sku = :sku AND world_version = :wv AND scenario_id = :sc
          AND origin_date <= :od AND status IN ('PENDING', 'APPROVED')
          {loc_filter}
        ORDER BY destination_location_id, source_location_id NULLS LAST, recommendation_id
    """), plan_params).mappings().all()

    if not plan_rows:
        return resolved_inv_id, 0, None, None, None, [], {}, {}, inventory_source

    transfer_rows = [r for r in plan_rows if int(r["proposed_qty"]) > 0]
    if not transfer_rows:
        return resolved_inv_id, 0, None, None, None, [], {}, {}, inventory_source

    donor_stock_map: dict[str, int] = {}
    donor_avail_remaining: dict[str, int] = {}
    validated_lines: list[tuple[str, str, int, bool]] = []
    transfer_evidence: list[dict[str, object]] = []
    tracked_eta_revisions: dict[str, str] = {}
    all_costs_known = True
    total_cost_lo = Decimal("0.00")
    total_cost_hi = Decimal("0.00")

    # Check shared lane capacity across ALL validated lines sharing the same (src, dst) lane
    lane_used_qty: dict[str, int] = {}
    for r in transfer_rows:
        rec_id_str = str(r["recommendation_id"])
        src = r["source_location_id"]
        dst = str(r["destination_location_id"])
        qty = int(r["proposed_qty"])
        if not src or str(src) == dst:
            issues.append(f"INVALID_TRANSFER_LINE_SCOPE:{rec_id_str}")
            continue
        src_id = str(src)

        if src_id not in donor_avail_remaining:
            phys, resv, comm_out, src_label = _resolve_location_stock_and_holds(
                conn, sku=sku, location_id=src_id,
                world_version=world_version, scenario_id=scenario_id,
                origin_date=origin_date, exclude_plan_run_id=plan_run_id,
            )
            if phys is None:
                issues.append(f"MISSING_DONOR_STOCK:{src_id}")
                missing.append(f"MISSING_DONOR_STOCK:{src_id}")
                donor_avail_remaining[src_id] = -1  # sentinel for missing
            else:
                usable = max(0, phys - resv - comm_out)
                donor_stock_map[src_id] = usable
                donor_avail_remaining[src_id] = usable
                transfer_evidence.append({
                    "kind": "DONOR_STOCK_CHECK",
                    "location_id": src_id,
                    "physical_stock": phys,
                    "active_reserved": resv,
                    "active_committed_out": comm_out,
                    "usable_donor_stock": usable,
                    "source": src_label,
                })

        if donor_avail_remaining[src_id] < 0:
            continue
        if qty > donor_avail_remaining[src_id]:
            issues.append(f"DONOR_CAPACITY_EXCEEDED:{src_id}:need={qty}:avail={donor_avail_remaining[src_id]}")
            continue

        lane = conn.execute(text("""
            SELECT lane_id, lead_time_days, max_capacity_units, case_pack_units,
                   unit_transfer_cost, is_active
            FROM inventory.transfer_lane
            WHERE world_version = :wv AND scenario_id = :sc
              AND origin_location_id = :src AND destination_location_id = :dst
        """), {"wv": world_version, "sc": scenario_id, "src": src_id, "dst": dst}).mappings().first()

        if lane is None or not bool(lane["is_active"]):
            issues.append(f"TRANSFER_LANE_UNAVAILABLE:{src_id}->{dst}")
            continue
        case_pack = int(lane["case_pack_units"])
        if case_pack > 1 and qty % case_pack != 0:
            issues.append(f"TRANSFER_CASE_PACK_VIOLATION:{src_id}->{dst}:qty={qty}:pack={case_pack}")
            continue
        max_cap = int(lane["max_capacity_units"]) if lane["max_capacity_units"] is not None else None
        lane_id_str = str(lane["lane_id"])
        already_on_lane = lane_used_qty.get(lane_id_str, 0)
        if max_cap is not None and already_on_lane + qty > max_cap:
            issues.append(f"TRANSFER_LANE_CAPACITY_EXCEEDED:{src_id}->{dst}:qty={already_on_lane + qty}:cap={max_cap}")
            continue

        # Actual ETA vs demand_deadline (NEVER use stock_feasible as arrives_in_time!)
        ship = conn.execute(text("""
            SELECT s.shipment_id, r.revision_id, r.expected_arrival, r.status
            FROM inventory.inbound_shipment s
            JOIN LATERAL (
                SELECT revision_id, expected_arrival, status
                FROM inventory.inbound_eta_revision er
                WHERE er.shipment_id = s.shipment_id
                  AND er.revision_kind = 'PLANNING' AND er.available_at <= :cutoff
                ORDER BY er.available_at DESC, er.effective_at DESC, er.is_initial ASC, er.revision_id DESC
                LIMIT 1
            ) r ON true
            WHERE s.world_version = :wv AND s.scenario_id = :sc
              AND s.sku = :sku
              AND s.origin_location_id = :src AND s.destination_location_id = :dst
              AND s.available_at <= :cutoff
              AND r.status NOT IN ('CANCELLED', 'RECEIVED')
            ORDER BY r.expected_arrival ASC, s.shipment_id
            LIMIT 1
        """), {
            "wv": world_version, "sc": scenario_id, "sku": sku,
            "src": src_id, "dst": dst, "cutoff": business_cutoff(origin_date),
        }).mappings().first()

        eta_date: date | None = None
        eta_source = "MISSING_ETA"
        shipment_id_str: str | None = None
        revision_id_str: str | None = None
        if ship is not None and ship["expected_arrival"] is not None:
            eta_date = ship["expected_arrival"].astimezone(UTC).date()
            shipment_id_str = str(ship["shipment_id"])
            revision_id_str = str(ship["revision_id"])
            tracked_eta_revisions[shipment_id_str] = revision_id_str
            arrives_in_time = eta_date <= demand_deadline
            eta_source = "INBOUND_ETA_REVISION"
        elif lane["lead_time_days"] is not None:
            eta_date = origin_date + timedelta(days=int(lane["lead_time_days"]))
            arrives_in_time = eta_date <= demand_deadline
            eta_source = "TRANSFER_LANE_LEAD_TIME"
        else:
            arrives_in_time = False
            issues.append(f"MISSING_TRANSFER_ETA:{src_id}->{dst}")

        # Line-level cost attribution (never substitute 0.00 when missing!)
        line_cost_lo: Decimal | None = None
        line_cost_hi: Decimal | None = None
        imp = r["impact"]
        if isinstance(imp, str):
            imp = json.loads(imp)
        if isinstance(imp, dict):
            if imp.get("estimated_transfer_cost_low") is not None:
                line_cost_lo = Decimal(str(imp["estimated_transfer_cost_low"]))
            if imp.get("estimated_transfer_cost_high") is not None:
                line_cost_hi = Decimal(str(imp["estimated_transfer_cost_high"]))
        if (line_cost_lo is None or line_cost_hi is None) and lane["unit_transfer_cost"] is not None:
            uc = Decimal(str(lane["unit_transfer_cost"]))
            line_cost_lo = (uc * qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            line_cost_hi = (uc * qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        if line_cost_lo is None or line_cost_hi is None:
            all_costs_known = False
        else:
            total_cost_lo += line_cost_lo
            total_cost_hi += line_cost_hi

        donor_avail_remaining[src_id] -= qty
        lane_used_qty[lane_id_str] = already_on_lane + qty
        validated_lines.append((src_id, dst, qty, arrives_in_time))
        transfer_evidence.append({
            "kind": "VALIDATED_TRANSFER_LINE",
            "recommendation_id": rec_id_str,
            "plan_run_id": str(plan_run_id),
            "lane_id": str(lane["lane_id"]),
            "case_pack_units": case_pack,
            "max_capacity_units": max_cap,
            "lead_time_days": int(lane["lead_time_days"]) if lane["lead_time_days"] is not None else None,
            "unit_transfer_cost": str(lane["unit_transfer_cost"]) if lane["unit_transfer_cost"] is not None else None,
            "source": src_id,
            "destination": dst,
            "qty": qty,
            "eta_date": eta_date.isoformat() if eta_date is not None else None,
            "demand_deadline": demand_deadline.isoformat(),
            "eta_source": eta_source,
            "arrives_in_time": arrives_in_time,
            "shipment_id": shipment_id_str,
            "eta_revision_id": revision_id_str,
            "cost_low": str(line_cost_lo) if line_cost_lo is not None else None,
            "cost_high": str(line_cost_hi) if line_cost_hi is not None else None,
        })

    if not validated_lines:
        return resolved_inv_id, 0, None, None, None, transfer_evidence, tracked_eta_revisions, donor_stock_map, inventory_source

    total_qty = sum(q for _, _, q, _ in validated_lines)
    return (
        resolved_inv_id,
        total_qty,
        total_cost_lo if all_costs_known else None,
        total_cost_hi if all_costs_known else None,
        validated_lines,
        transfer_evidence,
        tracked_eta_revisions,
        donor_stock_map,
        inventory_source,
    )


def load_commercial_evidence(
    conn: Connection,
    *,
    sku: str,
    world_version: str,
    scenario_id: str = "baseline",
    origin_date: date,
    location_scope: str = "NATIONAL",
    competitive_ref_id: UUID | None = None,
    inventory_ref_id: UUID | None = None,
    commodity_ref_id: UUID | None = None,
    commodity_recommendation_ref_id: UUID | None = None,
    promotion_ref_id: UUID | None = None,
    demand_deadline: date | None = None,
) -> CommercialEvidence:
    """Load scoped commercial decision evidence from PostgreSQL."""
    missing: list[str] = []
    issues: list[str] = []
    deadline = demand_deadline or (origin_date + timedelta(days=7))

    prod = conn.execute(text("""
        SELECT sku, category, cost, is_kvi
        FROM core.product
        WHERE sku = :sku AND world_version = :wv
    """), {"sku": sku, "wv": world_version}).mappings().first()
    if prod is None:
        return CommercialEvidence(
            found=False, sku=sku, category=None, world_version=world_version,
            scenario_id=scenario_id, location_scope=location_scope, origin_date=origin_date,
            current_price=None, match_price=None, unit_cost=None,
            hold_demand=None, match_demand=None, available_inventory=None,
            transfer_qty=0, transfer_cost_low=None, transfer_cost_high=None,
            competitive_ref_id=None, inventory_ref_id=None, demand_deadline=deadline,
            missing_reasons=(f"MISSING_PRODUCT:{sku}:{world_version}",),
        )

    unit_cost = Decimal(str(prod["cost"]))
    category = str(prod["category"])

    cur_price_val = conn.execute(text("""
        SELECT price FROM facts.our_price
        WHERE sku = :sku AND world_version = :wv AND price_date <= :od
        ORDER BY price_date DESC LIMIT 1
    """), {"sku": sku, "wv": world_version, "od": origin_date}).scalar()
    current_price = Decimal(str(cur_price_val)) if cur_price_val is not None else None
    if current_price is None:
        missing.append(f"MISSING_OUR_PRICE:{sku}")

    # Strictly scoped competitive recommendation lookup (NO raw competitor fallback)
    comp_row = None
    if competitive_ref_id is not None:
        comp_row = conn.execute(text("""
            SELECT id, agent, action_type, status, proposal, scope, evidence, narrative,
                   as_of_date, expires_at, created_at, data_snapshot_id,
                   content_checksum, recommendation_evidence_fingerprint, data_fingerprint
            FROM recs.recommendation
            WHERE id = :cid
        """), {"cid": competitive_ref_id}).mappings().first()
        if comp_row is None:
            missing.append(f"COMPETITIVE_REF_NOT_FOUND:{competitive_ref_id}")
        else:
            sc = comp_row["scope"]
            if isinstance(sc, str):
                sc = json.loads(sc)
            sc_sku = sc.get("sku") if isinstance(sc, dict) else None
            snap_id = str(comp_row["data_snapshot_id"])
            snap_world = snap_id.split("@", 1)[0]
            if comp_row["agent"] != "competitive":
                missing.append(f"COMPETITIVE_REF_WRONG_AGENT:{comp_row['agent']}")
                comp_row = None
            elif sc_sku != sku:
                missing.append(f"COMPETITIVE_REF_SKU_MISMATCH:{sc_sku}!={sku}")
                comp_row = None
            elif snap_world != world_version:
                missing.append(f"COMPETITIVE_REF_WORLD_MISMATCH:{snap_world}!={world_version}")
                comp_row = None
            elif comp_row["as_of_date"] > origin_date:
                missing.append(f"COMPETITIVE_REF_FUTURE_DATE:{comp_row['as_of_date']}>{origin_date}")
                comp_row = None
            elif comp_row["expires_at"] is not None and comp_row["expires_at"] <= business_cutoff(origin_date):
                missing.append(f"COMPETITIVE_REF_EXPIRED:{competitive_ref_id}")
                comp_row = None
            elif comp_row["status"] not in ("PENDING", "APPROVED"):
                missing.append(f"COMPETITIVE_REF_INELIGIBLE_STATUS:{comp_row['status']}")
                comp_row = None
    else:
        comp_row = conn.execute(text("""
            SELECT id, agent, action_type, status, proposal, scope, evidence, narrative,
                   as_of_date, expires_at, created_at, data_snapshot_id,
                   content_checksum, recommendation_evidence_fingerprint, data_fingerprint
            FROM recs.recommendation
            WHERE agent = 'competitive'
              AND scope->>'sku' = :sku
              AND split_part(data_snapshot_id, '@', 1) = :wv
              AND as_of_date <= :od
              AND status IN ('PENDING', 'APPROVED')
              AND (expires_at IS NULL OR expires_at > :cutoff)
            ORDER BY as_of_date DESC, created_at DESC, id
            LIMIT 1
        """), {"sku": sku, "wv": world_version, "od": origin_date,
              "cutoff": business_cutoff(origin_date)}).mappings().first()

    match_price: Decimal | None = None
    resolved_comp_id: UUID | None = None
    competitive_source: dict[str, object] | None = None
    if comp_row is not None:
        resolved_comp_id = UUID(str(comp_row["id"]))
        competitive_source = _extract_competitive_source(comp_row)
        act = str(comp_row["action_type"])
        prop = comp_row["proposal"]
        if isinstance(prop, str):
            prop = json.loads(prop)
        rec_option = str(prop.get("recommended_option", "")).upper() if isinstance(prop, dict) else ""
        if act == "HOLD" or rec_option == "HOLD":
            match_price = current_price
        elif isinstance(prop, dict):
            np = prop.get("new_price") or prop.get("proposed_price")
            if np is not None:
                match_price = Decimal(str(np))
            else:
                missing.append(f"COMPETITIVE_REF_MISSING_PROPOSED_PRICE:{resolved_comp_id}")
        else:
            missing.append(f"COMPETITIVE_REF_INVALID_PROPOSAL:{resolved_comp_id}")
    elif competitive_ref_id is None:
        missing.append(f"MISSING_VALIDATED_COMPETITIVE_REC:{sku}:{world_version}")

    # Validated transfer plan lines (NO quantity-only fallback, NO stock_feasible-as-ETA!)
    (
        resolved_inv_id,
        transfer_qty,
        transfer_cost_low,
        transfer_cost_high,
        transfer_lines,
        transfer_evidence,
        tracked_eta_revisions,
        donor_stock_map,
        inventory_source,
    ) = _resolve_transfer_plan_evidence(
        conn,
        sku=sku,
        world_version=world_version,
        scenario_id=scenario_id,
        origin_date=origin_date,
        location_scope=location_scope,
        demand_deadline=deadline,
        inventory_ref_id=inventory_ref_id,
        missing=missing,
        issues=issues,
    )

    # Exclude this plan only for donors whose lines are actually being evaluated.
    # Other approvals consume capacity, including at ordinary retail stores.
    plan_by_source = {
        t["source"]: UUID(t["plan_run_id"])
        for t in transfer_evidence if t["kind"] == "VALIDATED_TRANSFER_LINE"
    }
    location_stock: dict[str, int] = {}
    if location_scope == "NATIONAL":
        store_ids = [
            str(r[0])
            for r in conn.execute(text("""
                SELECT store_id FROM core.store WHERE world_version = :wv ORDER BY store_id
            """), {"wv": world_version}).all()
        ]
        if not store_ids:
            store_ids = [
                str(r[0])
                for r in conn.execute(text("""
                    SELECT DISTINCT store_id FROM facts.stock_snapshot
                    WHERE sku = :sku AND world_version = :wv AND snapshot_date <= :od
                    ORDER BY store_id
                """), {"sku": sku, "wv": world_version, "od": origin_date}).all()
            ]
        for sid in store_ids:
            phys, resv, comm_out, _src_lbl = _resolve_location_stock_and_holds(
                conn, sku=sku, location_id=sid,
                world_version=world_version, scenario_id=scenario_id, origin_date=origin_date,
                exclude_plan_run_id=plan_by_source.get(sid),
            )
            if phys is not None:
                location_stock[sid] = max(0, phys - resv - comm_out)
            else:
                missing.append(f"MISSING_INVENTORY_STORE:{sid}")
                issues.append(f"MISSING_INVENTORY_STORE:{sid}")
        available_inventory = sum(location_stock.values()) if location_stock else None
    else:
        phys, resv, comm_out, _src_lbl = _resolve_location_stock_and_holds(
            conn, sku=sku, location_id=location_scope,
            world_version=world_version, scenario_id=scenario_id, origin_date=origin_date,
            exclude_plan_run_id=plan_by_source.get(location_scope),
        )
        if phys is not None:
            usable = max(0, phys - resv - comm_out)
            location_stock[location_scope] = usable
            available_inventory = usable
        else:
            available_inventory = None

    if available_inventory is None:
        missing.append(f"MISSING_INVENTORY:{sku}:{location_scope}")

    # Merge validated donor stock entries so network conservation sees warehouses lacking store snapshots
    for donor_id, donor_usable in donor_stock_map.items():
        location_stock.setdefault(donor_id, donor_usable)

    # Strictly scoped commodity cost estimate integration
    comm_row = None
    if commodity_ref_id is not None:
        comm_row = conn.execute(text("""
            SELECT estimate_id, commodity_id, as_of_date, previous_unit_cost,
                   projected_unit_cost, effective_saving_per_unit, cost_change_pct,
                   earliest_applicable_date, supplier_pass_through, cost_status,
                   reason_codes, evidence_fingerprint, created_at
            FROM commodity.cost_estimate
            WHERE estimate_id = :eid AND sku = :sku
              AND world_version = :wv AND scenario_id = :sc
              AND as_of_date <= :od AND earliest_applicable_date <= :od AND cost_status = 'ESTIMATE'
        """), {
            "eid": commodity_ref_id, "sku": sku, "wv": world_version,
            "sc": scenario_id, "od": origin_date,
        }).mappings().first()
    else:
        comm_row = conn.execute(text("""
            SELECT estimate_id, commodity_id, as_of_date, previous_unit_cost,
                   projected_unit_cost, effective_saving_per_unit, cost_change_pct,
                   earliest_applicable_date, supplier_pass_through, cost_status,
                   reason_codes, evidence_fingerprint, created_at
            FROM commodity.cost_estimate
            WHERE sku = :sku AND world_version = :wv AND scenario_id = :sc
              AND as_of_date <= :od AND earliest_applicable_date <= :od AND cost_status = 'ESTIMATE'
            ORDER BY as_of_date DESC, created_at DESC, estimate_id
            LIMIT 1
        """), {"sku": sku, "wv": world_version, "sc": scenario_id, "od": origin_date}).mappings().first()

    if commodity_ref_id is not None and comm_row is None:
        missing.append(f"INVALID_COMMODITY_REF:{commodity_ref_id}")
    resolved_comm_id: UUID | None = UUID(str(comm_row["estimate_id"])) if comm_row is not None else None
    projected_unit_cost: Decimal | None = Decimal(str(comm_row["projected_unit_cost"])) if comm_row is not None else None
    commodity_source: dict[str, object] | None = (
        _extract_commodity_source(comm_row) if comm_row is not None else None
    )

    # Distinct optional commodity.recommendation reference (never substituted into commodity_ref_id!)
    commodity_recommendation_source: dict[str, object] | None = None
    if commodity_recommendation_ref_id is not None:
        comm_rec_row = conn.execute(text("""
            SELECT recommendation_id, agent_run_id, commodity_id, sku, world_version,
                   scenario_id, business_date, knowledge_cutoff, source_quote_ids,
                   recommended_action, risk_classification, status, explanation,
                   evidence_quality, evidence_fingerprint, content_checksum, created_at
            FROM commodity.recommendation
            WHERE recommendation_id = :crid
              AND sku = :sku AND world_version = :wv AND scenario_id = :sc
              AND business_date <= :od
        """), {
            "crid": commodity_recommendation_ref_id,
            "sku": sku,
            "wv": world_version,
            "sc": scenario_id,
            "od": origin_date,
        }).mappings().first()
        if comm_rec_row is not None:
            commodity_recommendation_source = _extract_commodity_recommendation_source(comm_rec_row)
        else:
            issues.append(f"COMMODITY_RECOMMENDATION_REF_NOT_FOUND_OR_SCOPED:{commodity_recommendation_ref_id}")

    # Optional scoped promotion recommendation reference (only loaded when explicitly supplied!)
    resolved_promo_id: UUID | None = None
    promotion_source: dict[str, object] | None = None
    if promotion_ref_id is not None:
        promo_row = conn.execute(text("""
            SELECT recommendation_id, campaign_ref, campaign_revision, sku, category,
                   world_version, scenario_id, store_scope, business_date,
                   window_start, window_end, action, regular_price, recommended_promo_price,
                   currency, net_contribution, delta_vs_baseline, incremental_fixed_cost,
                   funding_applied, available_stock_units, fulfilled_units,
                   requires_escalation, alternatives_json, content_checksum,
                   evidence_fingerprint, policy_digest, status
            FROM promotion.recommendation
            WHERE recommendation_id = :pid
        """), {"pid": promotion_ref_id}).mappings().first()
        if promo_row is None:
            issues.append(f"PROMOTION_REF_NOT_FOUND:{promotion_ref_id}")
        elif (
            promo_row["sku"] != sku
            or promo_row["world_version"] != world_version
            or promo_row["scenario_id"] != scenario_id
        ):
            issues.append(f"PROMOTION_REF_SCOPE_MISMATCH:{promotion_ref_id}")
        elif promo_row["business_date"] > origin_date:
            issues.append(f"PROMOTION_REF_FUTURE_DATE:{promo_row['business_date']}>{origin_date}")
        elif promo_row["status"] not in ("PENDING", "APPROVED"):
            issues.append(f"PROMOTION_REF_INELIGIBLE_STATUS:{promo_row['status']}")
        else:
            resolved_promo_id = UUID(str(promo_row["recommendation_id"]))
            promotion_source = _extract_promotion_source(promo_row)

    # Per-store daily forecast resolution BEFORE summing (never mix historical store map with forecast total!)
    demand_store_ids = (
        sorted(
            str(r[0])
            for r in conn.execute(text("""
                SELECT store_id FROM core.store WHERE world_version = :wv ORDER BY store_id
            """), {"wv": world_version}).all()
        )
        if location_scope == "NATIONAL"
        else [location_scope]
    )

    fc_run_id, fc_by_store, fc_dates_by_store, dup_stores = resolve_eligible_forecast_window(
        conn,
        world_version=world_version,
        scenario_id=scenario_id,
        sku=sku,
        origin_date=origin_date,
        location_scope=location_scope,
    )
    if location_scope == "NATIONAL":
        demand_store_ids = sorted(set(demand_store_ids) | set(fc_dates_by_store.keys()))

    # Build the single authoritative per-store demand map (NO mixing forecast total with historical map!)
    location_demand: dict[str, int] = {}
    fallback_stores: list[str] = []
    missing_periods: dict[str, int] = {}
    coverage_by_store: dict[str, dict[str, object]] = {}
    used_forecast_any = False
    for sid in demand_store_ids:
        if sid in dup_stores:
            issues.append(f"DUPLICATE_FORECAST_TARGET_DATE:{sid}")
            missing_periods[sid] = 7
            coverage_by_store[sid] = {
                "source": "DUPLICATE_TARGET_DATE", "covered_days": fc_dates_by_store.get(sid, 0),
                "missing_days": 7, "duplicate_target_dates": True,
            }
            continue
        date_cnt = fc_dates_by_store.get(sid, 0)
        if sid in fc_by_store and date_cnt == 7:
            location_demand[sid] = _round_units(fc_by_store[sid])
            used_forecast_any = True
            coverage_by_store[sid] = {
                "source": "PERSISTED_FORECAST", "covered_days": 7,
                "missing_days": 0, "duplicate_target_dates": False,
            }
            continue
        if 0 < date_cnt < 7:
            missing_periods[sid] = 7 - date_cnt
        dem_row = conn.execute(text("""
            SELECT COUNT(*)::int AS days_cnt, SUM(units)::numeric AS tot_units
            FROM facts.sales_daily
            WHERE sku = :sku AND store_id = :loc AND world_version = :wv
              AND sales_date BETWEEN :od - INTERVAL '6 days' AND :od
        """), {"sku": sku, "loc": sid, "wv": world_version, "od": origin_date}).mappings().one()
        days_cnt = int(dem_row["days_cnt"])
        if days_cnt == 7 and dem_row["tot_units"] is not None:
            location_demand[sid] = _round_units(Decimal(str(dem_row["tot_units"])))
            fallback_stores.append(sid)
            coverage_by_store[sid] = {
                "source": "TRAILING_7D_FALLBACK", "covered_days": 7,
                "missing_days": 0, "duplicate_target_dates": False,
            }
        elif 0 < days_cnt < 7 and dem_row["tot_units"] is not None:
            # Partial history MUST NOT silently become a full-week total!
            fallback_stores.append(sid)
            missing_periods[sid] = max(missing_periods.get(sid, 0), 7 - days_cnt)
            issues.append(f"PARTIAL_TRAILING_HISTORY:{sid}:days={days_cnt}")
            location_demand[sid] = _round_units(Decimal(str(dem_row["tot_units"])))
            coverage_by_store[sid] = {
                "source": "PARTIAL_TRAILING_7D_FALLBACK", "covered_days": days_cnt,
                "missing_days": 7 - days_cnt, "duplicate_target_dates": False,
            }
        else:
            # NEVER treat missing rows as observed zero!
            missing_periods[sid] = 7
            issues.append(f"MISSING_DEMAND_STORE:{sid}")
            coverage_by_store[sid] = {
                "source": "MISSING", "covered_days": date_cnt,
                "missing_days": 7, "duplicate_target_dates": False,
            }

    if used_forecast_any and not fallback_stores and not missing_periods:
        fc_source = "PERSISTED_FORECAST"
        demand_basis = "PERSISTED_FORECAST_BY_STORE"
    elif used_forecast_any:
        fc_source = "PERSISTED_FORECAST"
        demand_basis = "MIXED_FORECAST_AND_TRAILING_FALLBACK"
    elif location_demand:
        fc_source = "TRAILING_7D_FALLBACK"
        demand_basis = "TRAILING_7D_FALLBACK"
    else:
        fc_source = "MISSING_DEMAND_EVIDENCE"
        demand_basis = "MISSING_DEMAND_EVIDENCE"
        missing.append(f"MISSING_DEMAND:{sku}:{location_scope}")

    # Every aggregate is derived strictly from the same scoped map
    hold_demand = sum(location_demand.values()) if location_demand else None
    # Constant-demand diagnostic when no validated price-response elasticity evidence exists
    match_location_demand = dict(location_demand) if location_demand else None
    match_demand = hold_demand

    found = (
        not any(reason.startswith(("MISSING_INVENTORY_STORE:", "INVALID_COMMODITY_REF:")) for reason in missing)
        and (inventory_ref_id is None or resolved_inv_id is not None)
        and current_price is not None
        and match_price is not None
        and available_inventory is not None
        and hold_demand is not None
    )
    return CommercialEvidence(
        found=found,
        sku=sku,
        category=category,
        world_version=world_version,
        scenario_id=scenario_id,
        location_scope=location_scope,
        origin_date=origin_date,
        current_price=current_price,
        match_price=match_price,
        unit_cost=unit_cost,
        hold_demand=hold_demand,
        match_demand=match_demand,
        available_inventory=available_inventory,
        transfer_qty=transfer_qty,
        transfer_cost_low=transfer_cost_low,
        transfer_cost_high=transfer_cost_high,
        competitive_ref_id=resolved_comp_id,
        inventory_ref_id=resolved_inv_id,
        commodity_ref_id=resolved_comm_id,
        projected_unit_cost=projected_unit_cost,
        forecast_source=fc_source,
        forecast_run_id=fc_run_id,
        location_stock=location_stock or None,
        location_demand=location_demand or None,
        match_location_demand=match_location_demand,
        demand_basis=demand_basis,
        forecast_fallback_stores=tuple(sorted(fallback_stores)),
        forecast_missing_periods=missing_periods or None,
        forecast_coverage_by_store=coverage_by_store or None,
        price_response_basis="CONSTANT_DEMAND_NO_ELASTICITY_DIAGNOSTIC",
        demand_deadline=deadline,
        transfer_lines=transfer_lines,
        transfer_evidence=transfer_evidence or None,
        tracked_eta_revisions=tracked_eta_revisions or None,
        evidence_issues=tuple(issues),
        evidence_origin="POSTGRESQL",
        missing_reasons=tuple(missing),
        competitive_source=competitive_source,
        inventory_source=inventory_source,
        commodity_source=commodity_source,
        commodity_recommendation_source=commodity_recommendation_source,
        promotion_ref_id=resolved_promo_id,
        promotion_source=promotion_source,
    )
