"""Pure multi-agent decision provenance builder and v1/v2 normalizer (Phase 6B).

Rules:
- Pure functions only: zero database, network, or agent imports.
- Distinguishes four independent dimensions plus influence scope:
  1. `link_status`: LINKED | NOT_LINKED
  2. `source_availability`: AVAILABLE | NOT_SNAPSHOTTED | NOT_APPLICABLE | MISSING | STALE | MALFORMED | UNKNOWN
  3. `consumption_status`: CONSUMED | NOT_CONSUMED
  4. `influence_status`: INFLUENTIAL | NO_MEASURABLE_DELTA | INDETERMINATE | NOT_ASSESSED
  5. `influence_scope`: subset of EVALUATED_ALTERNATIVES | SELECTED_ACTION | CONSTRAINTS | ESCALATION | NONE
- Never invents influence percentages, weights, scores, or missing rationales.
- Never substitutes `commodity.cost_estimate.estimate_id` for `commodity.recommendation.recommendation_id`.
- Preserves strict backward compatibility with historical v1 snapshots without querying
  mutable upstream records.
"""
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
import json
from typing import Any

from contracts.commercial_decisions import (
    AgentContribution,
    CommercialAlternative,
    EVIDENCE_SNAPSHOT_SCHEMA_V2,
    ProvenanceConsumptionStatus,
    ProvenanceInfluenceScope,
    ProvenanceInfluenceStatus,
    ProvenanceLinkStatus,
    ProvenanceSourceAvailability,
)

AGENT_ORDER: tuple[str, ...] = ("competitive", "inventory", "commodity")
SOURCE_TABLES: dict[str, str] = {
    "competitive": "recs.recommendation",
    "inventory": "inventory.recommendation",
    "commodity": "commodity.cost_estimate",
    "promotion": "promotion.recommendation",
}
_ELIGIBLE_ACTIVE_STATUSES: frozenset[str] = frozenset({"PENDING", "APPROVED", "ESTIMATE"})
_STALE_STATUSES: frozenset[str] = frozenset({
    "SUPERSEDED",
    "EXPIRED",
    "REJECTED",
    "BLOCKED",
    "STALE",
    "QUARANTINED",
    "INSUFFICIENT_EVIDENCE",
})
_INVENTORY_CONSTRAINT_PREFIXES: tuple[str, ...] = (
    "INVENTORY_SHORTAGE",
    "TRANSFER_",
    "DONOR_",
    "MISSING_TRANSFER_ETA",
    "UNGROUNDED_TRANSFER_QUANTITY_BLOCKED",
    "CONTRADICTORY_TRANSFER_PLAN_QTY",
    "INVALID_TRANSFER_",
    "MISSING_NETWORK_EVIDENCE_FOR_TRANSFER",
    "MISSING_INVENTORY_",
    "MISSING_STORE_STOCK",
    "INVENTORY_REF_",
)
_COMPETITIVE_REASON_CODES: frozenset[str] = frozenset({
    "INTERVENTION_INSUFFICIENT_FINANCIAL_EVIDENCE_REVIEW_REQUIRED",
    "INTERVENTION_FINANCIALLY_UNFAVORABLE_REVIEW_REQUIRED",
    "MISSING_MATCH_LOCATION_DEMAND_SPLIT",
    "INCOMPLETE_NATIONAL_DEMAND_BLOCKED",
})
_COMPETITIVE_CONSTRAINT_CODES: frozenset[str] = frozenset({
    "MISSING_MATCH_LOCATION_DEMAND_SPLIT",
    "INCOMPLETE_NATIONAL_DEMAND_BLOCKED",
})
_COMPETITIVE_ESCALATION_CODES: frozenset[str] = frozenset({
    "INTERVENTION_INSUFFICIENT_FINANCIAL_EVIDENCE_REVIEW_REQUIRED",
    "INTERVENTION_FINANCIALLY_UNFAVORABLE_REVIEW_REQUIRED",
    "MISSING_MATCH_LOCATION_DEMAND_SPLIT",
    "INCOMPLETE_NATIONAL_DEMAND_BLOCKED",
})
_INVENTORY_ESCALATION_PREFIXES: tuple[str, ...] = (
    "UNGROUNDED_TRANSFER_QUANTITY_BLOCKED",
    "CONTRADICTORY_TRANSFER_PLAN_QTY",
    "INVALID_TRANSFER_",
    "MISSING_NETWORK_EVIDENCE_FOR_TRANSFER",
    "INCOMPLETE_NATIONAL_DEMAND_BLOCKED",
)


def _as_decimal(val: Any) -> Decimal | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        d = Decimal(str(val))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return d if d.is_finite() else None


def _as_str(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, str):
        return val
    return str(val)


def _as_dict(val: Any) -> dict[str, Any] | None:
    if isinstance(val, str):
        try:
            parsed = json.loads(val)
        except Exception:
            return None
        return parsed if isinstance(parsed, dict) else None
    if isinstance(val, Mapping):
        return dict(val)
    return None


def _as_alt_dicts(alternatives: Sequence[Any] | None) -> list[dict[str, Any]]:
    if not isinstance(alternatives, Sequence) or isinstance(alternatives, (str, bytes)):
        return []
    out: list[dict[str, Any]] = []
    for item in alternatives:
        if isinstance(item, CommercialAlternative):
            out.append(item.model_dump(mode="json"))
        elif isinstance(item, Mapping):
            out.append(dict(item))
    return out


def _alt_action(alt: Mapping[str, Any]) -> str:
    return str(alt.get("action_type") or "")


def _alt_codes(alt: Mapping[str, Any]) -> list[str]:
    codes = alt.get("reason_codes")
    if isinstance(codes, Sequence) and not isinstance(codes, (str, bytes)):
        return [str(c) for c in codes]
    return []


def _source_availability_from_meta(
    *,
    linked: bool,
    meta: Mapping[str, Any] | None,
    is_v1: bool = False,
    meta_invalid: bool = False,
) -> ProvenanceSourceAvailability:
    if meta_invalid:
        return ProvenanceSourceAvailability.MALFORMED
    if meta is not None and meta.get("malformed") is True:
        return ProvenanceSourceAvailability.MALFORMED
    if meta is None:
        if not linked:
            return ProvenanceSourceAvailability.NOT_APPLICABLE
        if is_v1:
            return ProvenanceSourceAvailability.NOT_SNAPSHOTTED
        return ProvenanceSourceAvailability.MISSING
    if not linked and meta.get("source_record_id") is None:
        return ProvenanceSourceAvailability.NOT_APPLICABLE
    status = meta.get("source_status")
    if not isinstance(status, str) or not status.strip():
        return ProvenanceSourceAvailability.UNKNOWN
    upper = status.upper()
    if upper in _STALE_STATUSES:
        return ProvenanceSourceAvailability.STALE
    if upper in _ELIGIBLE_ACTIVE_STATUSES:
        return ProvenanceSourceAvailability.AVAILABLE
    return ProvenanceSourceAvailability.UNKNOWN


def _build_competitive_contribution(
    *,
    ref_id: str | None,
    source_meta: Mapping[str, Any] | None,
    source_meta_invalid: bool,
    snapshot: Mapping[str, Any],
    alt_dicts: list[dict[str, Any]],
    selected_action: str,
    reason_codes: list[str],
    escalation_required: bool,
    is_v1: bool,
) -> dict[str, Any]:
    linked = ref_id is not None
    meta = dict(source_meta) if isinstance(source_meta, Mapping) else None
    availability = _source_availability_from_meta(
        linked=linked,
        meta=meta,
        is_v1=is_v1,
        meta_invalid=source_meta_invalid,
    )
    evidence_malformed = meta is not None and meta.get("evidence_malformed") is True
    if evidence_malformed and availability == ProvenanceSourceAvailability.AVAILABLE:
        availability = ProvenanceSourceAvailability.MALFORMED

    missing_fields: list[str] = []
    findings: dict[str, Any] = {}
    evidence_refs: list[dict[str, Any]] = []
    rationale: str | None = None
    source_status: str | None = None
    source_checksum: str | None = None
    source_observed_at: str | None = None

    if meta is not None:
        source_status = _as_str(meta.get("source_status"))
        source_checksum = _as_str(meta.get("source_checksum_or_fingerprint"))
        source_observed_at = _as_str(meta.get("source_observed_at"))
        rationale = meta.get("rationale") if isinstance(meta.get("rationale"), str) else None
        for key in (
            "action_type",
            "competitor_id",
            "scope_name",
            "our_pack",
            "competitor_pack",
            "current_price",
            "competitor_price",
            "proposed_price",
            "gap_pct",
            "persistent_days",
            "recommended_option",
            "data_snapshot_id",
            "expires_at",
            "created_at",
        ):
            if meta.get(key) is not None:
                findings[key] = meta[key]
        raw_ev_refs = meta.get("evidence_refs")
        if isinstance(raw_ev_refs, list):
            evidence_refs = [dict(x) for x in raw_ev_refs if isinstance(x, Mapping)]
        if meta.get("evidence_malformed") is True:
            missing_fields.append("evidence_refs (malformed non-list JSONB in source record)")
        for field_name in (
            "competitor_id",
            "current_price",
            "competitor_price",
            "gap_pct",
            "persistent_days",
            "recommended_option",
            "source_status",
            "source_checksum_or_fingerprint",
            "rationale",
        ):
            if meta.get(field_name) is None:
                missing_fields.append(field_name)
    elif linked:
        if snapshot.get("current_price") is not None:
            findings["commercial_current_price"] = _as_str(snapshot.get("current_price"))
        if snapshot.get("match_price") is not None:
            findings["commercial_match_price"] = _as_str(snapshot.get("match_price"))
        if is_v1:
            missing_fields.extend([
                "source_status",
                "source_checksum_or_fingerprint",
                "source_observed_at",
                "competitor_id",
                "competitor_price",
                "gap_pct",
                "persistent_days",
                "recommended_option",
                "evidence_refs",
                "rationale",
            ])
        else:
            missing_fields.append("upstream_source_snapshot")

    # Consumption: only CONSUMED when linked AND match_price was actually supplied into graph.
    # A malformed secondary `evidence` array does NOT negate consumption of `proposal.new_price`.
    match_p = _as_decimal(snapshot.get("match_price"))
    cur_p = _as_decimal(snapshot.get("current_price"))
    hold_d = snapshot.get("hold_demand")
    match_d = snapshot.get("match_demand")
    loc_d = snapshot.get("location_demand")
    match_loc_d = snapshot.get("match_location_demand")

    meta_structurally_invalid = source_meta_invalid or (meta is not None and meta.get("malformed") is True)
    consumed_fields: list[str] = []
    if linked and match_p is not None and not meta_structurally_invalid:
        consumed_fields.append("match_price")
        if match_d is not None and hold_d is not None and match_d != hold_d:
            consumed_fields.append("match_demand")
        if (
            isinstance(match_loc_d, Mapping)
            and isinstance(loc_d, Mapping)
            and dict(match_loc_d) != dict(loc_d)
        ):
            consumed_fields.append("match_location_demand")

    consumed = len(consumed_fields) > 0
    evaluated_match_alts = [
        _alt_action(a)
        for a in alt_dicts
        if _alt_action(a) in ("MATCH_COMPETITOR", "MATCH_WITH_TRANSFER", "BEAT_COMPETITOR")
    ]
    triggered_codes = [c for c in reason_codes if c in _COMPETITIVE_REASON_CODES]
    constraint_codes = [c for c in triggered_codes if c in _COMPETITIVE_CONSTRAINT_CODES]
    esc_codes = [c for c in triggered_codes if c in _COMPETITIVE_ESCALATION_CODES]
    match_alt_selected = selected_action in ("MATCH_COMPETITOR", "MATCH_WITH_TRANSFER", "BEAT_COMPETITOR")
    match_differs_from_hold = (
        (match_p is not None and cur_p is not None and match_p != cur_p)
        or (match_d is not None and hold_d is not None and match_d != hold_d)
        or (
            isinstance(match_loc_d, Mapping)
            and isinstance(loc_d, Mapping)
            and dict(match_loc_d) != dict(loc_d)
        )
    )

    influence_scope: list[ProvenanceInfluenceScope] = []
    if not linked or meta_structurally_invalid:
        influence = ProvenanceInfluenceStatus.NOT_ASSESSED
        usage_summary = (
            "Malformed competitive provenance; influence not assessed."
            if meta_structurally_invalid
            else "No competitive recommendation record linked."
        )
    elif not consumed:
        influence = ProvenanceInfluenceStatus.NOT_ASSESSED
        usage_summary = "Competitive recommendation linked but no price/demand input was consumed."
    elif match_differs_from_hold and (evaluated_match_alts or match_alt_selected or triggered_codes):
        influence = ProvenanceInfluenceStatus.INFLUENTIAL
        if evaluated_match_alts:
            influence_scope.append(ProvenanceInfluenceScope.EVALUATED_ALTERNATIVES)
        if match_alt_selected:
            influence_scope.append(ProvenanceInfluenceScope.SELECTED_ACTION)
        if constraint_codes:
            influence_scope.append(ProvenanceInfluenceScope.CONSTRAINTS)
        if esc_codes:
            influence_scope.append(ProvenanceInfluenceScope.ESCALATION)
        if match_alt_selected:
            usage_summary = (
                f"match_price ({match_p}) vs current_price ({cur_p}) evaluated and selected {selected_action}."
            )
        elif triggered_codes:
            usage_summary = (
                f"match_price ({match_p}) vs current_price ({cur_p}) created competitive alternative(s) "
                f"{evaluated_match_alts} and triggered {triggered_codes}; final action remained {selected_action}."
            )
        else:
            usage_summary = (
                f"match_price ({match_p}) vs current_price ({cur_p}) created distinct competitive alternative(s) "
                f"{evaluated_match_alts}; final action remained {selected_action}."
            )
    elif not match_differs_from_hold:
        influence = ProvenanceInfluenceStatus.NO_MEASURABLE_DELTA
        influence_scope = [ProvenanceInfluenceScope.NONE]
        usage_summary = (
            f"match_price ({match_p}) equals current_price ({cur_p}) with identical demand; "
            "no distinct competitive alternative was generated."
        )
    else:
        influence = ProvenanceInfluenceStatus.INDETERMINATE
        usage_summary = "Competitive input was consumed, but downstream alternative impact could not be determined."

    if evidence_malformed and consumed:
        usage_summary = f"{usage_summary} Note: source evidence_refs array was malformed."

    return AgentContribution(
        agent="competitive",
        source_record_id=ref_id,
        source_table="recs.recommendation",
        source_status=source_status,
        source_checksum_or_fingerprint=source_checksum,
        source_observed_at=source_observed_at,
        secondary_source_record=None,
        link_status=ProvenanceLinkStatus.LINKED if linked else ProvenanceLinkStatus.NOT_LINKED,
        source_availability=availability,
        consumption_status=(
            ProvenanceConsumptionStatus.CONSUMED if consumed else ProvenanceConsumptionStatus.NOT_CONSUMED
        ),
        influence_status=influence,
        influence_scope=influence_scope,
        findings=findings,
        evidence_refs=evidence_refs,
        rationale=rationale,
        consumed_fields=consumed_fields,
        decision_usage={
            "evaluated_alternatives": evaluated_match_alts,
            "selected_action": selected_action,
            "selected_from_agent_option": match_alt_selected,
            "agent_triggered_escalation": bool(esc_codes),
            "recommendation_escalation_required": escalation_required,
            "triggered_reason_codes": triggered_codes,
            "malformed_fields": ["evidence_refs"] if evidence_malformed else [],
            "summary": usage_summary,
        },
        missing_fields=sorted(set(missing_fields)),
    ).model_dump(mode="json")


def _build_inventory_contribution(
    *,
    ref_id: str | None,
    source_meta: Mapping[str, Any] | None,
    source_meta_invalid: bool,
    snapshot: Mapping[str, Any],
    alt_dicts: list[dict[str, Any]],
    selected_action: str,
    reason_codes: list[str],
    stock_feasible: bool | None,
    escalation_required: bool,
    is_v1: bool,
) -> dict[str, Any]:
    linked = ref_id is not None
    meta = dict(source_meta) if isinstance(source_meta, Mapping) else None
    availability = _source_availability_from_meta(
        linked=linked,
        meta=meta,
        is_v1=is_v1,
        meta_invalid=source_meta_invalid,
    )

    missing_fields: list[str] = []
    findings: dict[str, Any] = {}
    evidence_refs: list[dict[str, Any]] = []
    rationale: str | None = None
    source_status: str | None = None
    source_checksum: str | None = None
    source_observed_at: str | None = None

    # Copy network/forecast fields already captured inside Commercial snapshot (factual only)
    for snap_key in (
        "available_inventory",
        "transfer_qty",
        "transfer_cost_low",
        "transfer_cost_high",
        "forecast_run_id",
        "forecast_source",
        "demand_basis",
        "demand_deadline",
    ):
        if snapshot.get(snap_key) is not None:
            findings[snap_key] = snapshot[snap_key]

    tx_ev = snapshot.get("transfer_evidence")
    if isinstance(tx_ev, list):
        for item in tx_ev:
            if isinstance(item, Mapping):
                evidence_refs.append(dict(item))

    if meta is not None:
        source_status = _as_str(meta.get("source_status"))
        source_checksum = _as_str(meta.get("source_checksum_or_fingerprint"))
        source_observed_at = _as_str(meta.get("source_observed_at"))
        rationale = meta.get("explanation") if isinstance(meta.get("explanation"), str) else None
        for key in (
            "run_id",
            "agent_version",
            "action_type",
            "proposed_qty",
            "residual_shortage_qty",
            "case_pack_qty",
            "stock_feasible",
            "risk_classification",
            "financial_status",
            "source_location_id",
            "destination_location_id",
            "content_checksum",
            "created_at",
            "expires_at",
        ):
            if meta.get(key) is not None:
                findings[key] = meta[key]
        for field_name in (
            "action_type",
            "risk_classification",
            "source_status",
            "source_checksum_or_fingerprint",
            "explanation",
        ):
            if meta.get(field_name) is None:
                missing_fields.append(field_name)
    elif linked:
        if is_v1:
            missing_fields.extend([
                "source_status",
                "source_checksum_or_fingerprint",
                "source_observed_at",
                "action_type",
                "risk_classification",
                "proposed_qty",
                "residual_shortage_qty",
                "agent_version",
                "explanation",
            ])
        else:
            missing_fields.append("upstream_source_snapshot")

    # Consumption: distinguish whether the Commercial algorithm consumed transfer lines/evidence
    # from the linked Inventory recommendation vs ledger-only baseline stock.
    tx_lines = snapshot.get("transfer_lines")
    tx_qty = snapshot.get("transfer_qty")
    has_tx_lines = isinstance(tx_lines, list) and len(tx_lines) > 0
    has_tx_qty_nonzero = isinstance(tx_qty, int) and tx_qty != 0
    has_tx_evidence = isinstance(tx_ev, list) and len(tx_ev) > 0
    has_tx_alts = any(
        _alt_action(a) in ("HOLD_WITH_TRANSFER", "MATCH_WITH_TRANSFER")
        for a in alt_dicts
    )
    transfer_cost_used = (
        snapshot.get("transfer_cost_low") is not None
        or snapshot.get("transfer_cost_high") is not None
    )

    consumed_fields: list[str] = []
    if linked and availability != ProvenanceSourceAvailability.MALFORMED:
        if has_tx_lines:
            consumed_fields.append("transfer_lines")
        if has_tx_qty_nonzero:
            consumed_fields.append("transfer_qty")
        if transfer_cost_used and (has_tx_lines or has_tx_qty_nonzero):
            if snapshot.get("transfer_cost_low") is not None:
                consumed_fields.append("transfer_cost_low")
            if snapshot.get("transfer_cost_high") is not None:
                consumed_fields.append("transfer_cost_high")
        if has_tx_evidence and "transfer_evidence" not in consumed_fields:
            consumed_fields.append("transfer_evidence")
        # Ledger stock is still recorded as baseline context, NOT claimed as an inventory.recommendation output
        # unless transfer/plan inputs were consumed OR an explicit inventory shortage/blocking issue is tied to it.

    consumed = len(consumed_fields) > 0
    evaluated_tx_alts = [
        _alt_action(a)
        for a in alt_dicts
        if _alt_action(a) in ("HOLD_WITH_TRANSFER", "MATCH_WITH_TRANSFER")
    ]
    tx_selected = selected_action in ("HOLD_WITH_TRANSFER", "MATCH_WITH_TRANSFER")
    inv_reason_codes = [
        c for c in reason_codes
        if any(c.startswith(pfx) for pfx in _INVENTORY_CONSTRAINT_PREFIXES)
    ]
    alt_inv_codes = [
        c for a in alt_dicts for c in _alt_codes(a)
        if any(c.startswith(pfx) for pfx in _INVENTORY_CONSTRAINT_PREFIXES)
    ]
    triggered_codes = sorted(set(inv_reason_codes + alt_inv_codes))

    # Check exact fulfillment delta from reconciliation when present
    recon = _as_dict(snapshot.get("reconciliation"))
    hold_fulfilled = None
    ht_fulfilled = None
    if recon is not None:
        h_rec = _as_dict(recon.get("hold"))
        ht_rec = _as_dict(recon.get("hold_with_transfer"))
        if h_rec is not None and isinstance(h_rec.get("total_fulfilled"), int):
            hold_fulfilled = h_rec["total_fulfilled"]
        if ht_rec is not None and isinstance(ht_rec.get("total_fulfilled"), int):
            ht_fulfilled = ht_rec["total_fulfilled"]
    fulfillment_delta = (
        ht_fulfilled - hold_fulfilled
        if (hold_fulfilled is not None and ht_fulfilled is not None)
        else None
    )

    agent_esc_codes = sorted({
        c for c in triggered_codes
        if any(c.startswith(pfx) for pfx in _INVENTORY_ESCALATION_PREFIXES)
    })
    influence_scope: list[ProvenanceInfluenceScope] = []
    if not linked or availability == ProvenanceSourceAvailability.MALFORMED:
        influence = ProvenanceInfluenceStatus.NOT_ASSESSED
        usage_summary = (
            "Malformed inventory provenance; influence not assessed."
            if availability == ProvenanceSourceAvailability.MALFORMED
            else "No inventory recommendation record linked; baseline stock feasibility comes from ledger/snapshot stock."
        )
    elif not consumed:
        if is_v1 and (stock_feasible is False or triggered_codes):
            influence = ProvenanceInfluenceStatus.INDETERMINATE
            usage_summary = (
                "Historical v1 snapshot links an inventory recommendation without capturing its action_type/proposed_qty; "
                "cannot prove whether shortage constraints came from that recommendation or baseline stock."
            )
        else:
            influence = ProvenanceInfluenceStatus.NOT_ASSESSED
            usage_summary = (
                "Inventory recommendation linked, but no transfer plan lines or transfer quantities "
                "were consumed by scenario evaluation."
            )
    elif tx_selected or evaluated_tx_alts or has_tx_alts or triggered_codes or (fulfillment_delta is not None and fulfillment_delta != 0):
        influence = ProvenanceInfluenceStatus.INFLUENTIAL
        if evaluated_tx_alts or has_tx_alts or (fulfillment_delta is not None and fulfillment_delta != 0):
            influence_scope.append(ProvenanceInfluenceScope.EVALUATED_ALTERNATIVES)
        if tx_selected:
            influence_scope.append(ProvenanceInfluenceScope.SELECTED_ACTION)
        if triggered_codes:
            influence_scope.append(ProvenanceInfluenceScope.CONSTRAINTS)
        if agent_esc_codes:
            influence_scope.append(ProvenanceInfluenceScope.ESCALATION)
        if tx_selected:
            usage_summary = f"Transfer plan evaluated and selected {selected_action}."
        elif triggered_codes and not evaluated_tx_alts:
            usage_summary = f"Inventory/transfer evidence triggered feasibility constraint(s): {triggered_codes}."
        else:
            delta_note = (
                f" (hold_with_transfer fulfillment delta: {fulfillment_delta:+d} units)"
                if fulfillment_delta is not None
                else ""
            )
            usage_summary = (
                f"Transfer plan evaluated alternative(s) {evaluated_tx_alts}{delta_note}; "
                f"final action remained {selected_action}."
            )
    elif fulfillment_delta == 0 and not triggered_codes:
        influence = ProvenanceInfluenceStatus.NO_MEASURABLE_DELTA
        influence_scope = [ProvenanceInfluenceScope.NONE]
        usage_summary = "Transfer evidence consumed with zero fulfillment delta and no triggered constraints."
    else:
        influence = ProvenanceInfluenceStatus.INDETERMINATE
        usage_summary = "Inventory transfer evidence was consumed, but decision delta could not be determined."

    return AgentContribution(
        agent="inventory",
        source_record_id=ref_id,
        source_table="inventory.recommendation",
        source_status=source_status,
        source_checksum_or_fingerprint=source_checksum,
        source_observed_at=source_observed_at,
        secondary_source_record=None,
        link_status=ProvenanceLinkStatus.LINKED if linked else ProvenanceLinkStatus.NOT_LINKED,
        source_availability=availability,
        consumption_status=(
            ProvenanceConsumptionStatus.CONSUMED if consumed else ProvenanceConsumptionStatus.NOT_CONSUMED
        ),
        influence_status=influence,
        influence_scope=influence_scope,
        findings=findings,
        evidence_refs=evidence_refs,
        rationale=rationale,
        consumed_fields=consumed_fields,
        decision_usage={
            "evaluated_alternatives": evaluated_tx_alts,
            "selected_action": selected_action,
            "stock_feasible": stock_feasible,
            "fulfillment_delta_units": fulfillment_delta,
            "agent_triggered_escalation": bool(agent_esc_codes),
            "recommendation_escalation_required": escalation_required,
            "triggered_reason_codes": triggered_codes,
            "summary": usage_summary,
        },
        missing_fields=sorted(set(missing_fields)),
    ).model_dump(mode="json")


def _build_commodity_contribution(
    *,
    cost_estimate_ref_id: str | None,
    source_meta: Mapping[str, Any] | None,
    source_meta_invalid: bool,
    comm_rec_meta: Mapping[str, Any] | None,
    snapshot: Mapping[str, Any],
    alt_dicts: list[dict[str, Any]],
    selected_action: str,
    reason_codes: list[str],
    is_v1: bool,
) -> dict[str, Any]:
    linked_estimate = cost_estimate_ref_id is not None
    meta = dict(source_meta) if isinstance(source_meta, Mapping) else None
    rec_meta = dict(comm_rec_meta) if isinstance(comm_rec_meta, Mapping) else None
    linked = linked_estimate or (rec_meta is not None and rec_meta.get("source_record_id") is not None)

    availability = _source_availability_from_meta(
        linked=linked_estimate,
        meta=meta,
        is_v1=is_v1,
        meta_invalid=source_meta_invalid,
    )
    secondary_availability: ProvenanceSourceAvailability | None = None
    if rec_meta is not None and rec_meta.get("source_record_id") is not None:
        secondary_availability = _source_availability_from_meta(
            linked=True,
            meta=rec_meta,
            is_v1=is_v1,
            meta_invalid=source_meta_invalid,
        )
    if not linked_estimate and secondary_availability is not None:
        availability = secondary_availability

    missing_fields: list[str] = []
    findings: dict[str, Any] = {}
    evidence_refs: list[dict[str, Any]] = []
    rationale: str | None = None
    source_status: str | None = None
    source_checksum: str | None = None
    source_observed_at: str | None = None

    if snapshot.get("unit_cost") is not None:
        findings["baseline_unit_cost"] = _as_str(snapshot.get("unit_cost"))
    if snapshot.get("projected_unit_cost") is not None:
        findings["projected_unit_cost"] = _as_str(snapshot.get("projected_unit_cost"))

    if meta is not None:
        source_status = _as_str(meta.get("source_status"))
        source_checksum = _as_str(meta.get("source_checksum_or_fingerprint"))
        source_observed_at = _as_str(meta.get("source_observed_at"))
        for key in (
            "commodity_id",
            "previous_unit_cost",
            "projected_unit_cost",
            "effective_saving_per_unit",
            "cost_change_pct",
            "supplier_pass_through",
            "earliest_applicable_date",
            "reason_codes",
            "created_at",
        ):
            if meta.get(key) is not None:
                findings[key] = meta[key]
        for field_name in (
            "commodity_id",
            "previous_unit_cost",
            "projected_unit_cost",
            "cost_change_pct",
            "supplier_pass_through",
            "earliest_applicable_date",
            "source_status",
            "source_checksum_or_fingerprint",
        ):
            if meta.get(field_name) is None:
                missing_fields.append(field_name)
    elif linked_estimate:
        if is_v1:
            missing_fields.extend([
                "commodity_id",
                "previous_unit_cost",
                "cost_change_pct",
                "supplier_pass_through",
                "earliest_applicable_date",
                "source_status",
                "source_checksum_or_fingerprint",
                "source_observed_at",
            ])
        else:
            missing_fields.append("upstream_cost_estimate_snapshot")

    secondary_record: dict[str, Any] | None = None
    if rec_meta is not None and rec_meta.get("source_record_id") is not None:
        quote_ids = rec_meta.get("source_quote_ids") if isinstance(rec_meta.get("source_quote_ids"), list) else []
        secondary_record = {
            "source_record_id": _as_str(rec_meta.get("source_record_id")),
            "source_table": "commodity.recommendation",
            "source_status": _as_str(rec_meta.get("source_status")),
            "source_availability": (
                secondary_availability.value
                if secondary_availability is not None
                else ProvenanceSourceAvailability.UNKNOWN.value
            ),
            "source_checksum_or_fingerprint": _as_str(rec_meta.get("source_checksum_or_fingerprint")),
            "source_observed_at": _as_str(rec_meta.get("source_observed_at")),
            "commodity_id": _as_str(rec_meta.get("commodity_id")),
            "recommended_action": _as_str(rec_meta.get("recommended_action")),
            "risk_classification": _as_str(rec_meta.get("risk_classification")),
            "evidence_quality": _as_str(rec_meta.get("evidence_quality")),
            "source_quote_ids": [str(q) for q in quote_ids],
            "rationale": rec_meta.get("rationale") if isinstance(rec_meta.get("rationale"), str) else None,
            "consumption_status": ProvenanceConsumptionStatus.NOT_CONSUMED.value,
            "note": (
                "Linked from commodity.recommendation; pricing engine consumes "
                "commodity.cost_estimate.projected_unit_cost only."
            ),
        }
        if isinstance(rec_meta.get("rationale"), str):
            rationale = rec_meta["rationale"]
        for qid in quote_ids:
            evidence_refs.append({"kind": "COMMODITY_SOURCE_QUOTE", "quote_id": str(qid)})
    else:
        missing_fields.append("commodity_recommendation_id")

    base_cost = _as_decimal(snapshot.get("unit_cost"))
    proj_cost = _as_decimal(snapshot.get("projected_unit_cost"))
    consumed_fields: list[str] = []
    if linked_estimate and proj_cost is not None and availability != ProvenanceSourceAvailability.MALFORMED:
        consumed_fields.append("projected_unit_cost")

    consumed = len(consumed_fields) > 0
    cost_delta: Decimal | None = (
        (proj_cost - base_cost) if (proj_cost is not None and base_cost is not None) else None
    )
    margin_floor_codes = sorted({
        c for a in alt_dicts for c in _alt_codes(a) if c == "BELOW_MARGIN_FLOOR"
    })
    commodity_codes = sorted({c for c in reason_codes if "COMMODITY" in c})
    # Only attribute BELOW_MARGIN_FLOOR to Commodity when projected_unit_cost actually differs from baseline.
    triggered_codes = (
        sorted(set(commodity_codes + margin_floor_codes))
        if (cost_delta is not None and cost_delta != Decimal("0"))
        else commodity_codes
    )
    baseline_margin_floor_codes = (
        margin_floor_codes if (cost_delta is not None and cost_delta == Decimal("0")) else []
    )

    influence_scope: list[ProvenanceInfluenceScope] = []
    if not linked or availability == ProvenanceSourceAvailability.MALFORMED:
        influence = ProvenanceInfluenceStatus.NOT_ASSESSED
        usage_summary = (
            "Malformed commodity provenance; influence not assessed."
            if availability == ProvenanceSourceAvailability.MALFORMED
            else "No commodity cost estimate or recommendation linked."
        )
    elif not consumed:
        influence = ProvenanceInfluenceStatus.NOT_ASSESSED
        usage_summary = (
            "Commodity recommendation linked as context only; no cost estimate projected_unit_cost was consumed."
            if secondary_record is not None and not linked_estimate
            else "Commodity cost estimate linked without a projected_unit_cost consumed by pricing math."
        )
    elif cost_delta is not None and cost_delta == Decimal("0"):
        influence = ProvenanceInfluenceStatus.NO_MEASURABLE_DELTA
        influence_scope = [ProvenanceInfluenceScope.NONE]
        usage_summary = (
            f"projected_unit_cost ({proj_cost}) equals baseline unit_cost ({base_cost}); "
            "consumed across all alternatives with zero unit cost delta."
        )
    elif cost_delta is not None and cost_delta != Decimal("0"):
        influence = ProvenanceInfluenceStatus.INFLUENTIAL
        influence_scope.append(ProvenanceInfluenceScope.EVALUATED_ALTERNATIVES)
        if margin_floor_codes:
            influence_scope.append(ProvenanceInfluenceScope.CONSTRAINTS)
        usage_summary = (
            f"projected_unit_cost ({proj_cost}) replaced baseline unit_cost ({base_cost}) "
            f"(delta={cost_delta:+}) across all evaluated alternatives. "
            "Action-selection reversal is not asserted without a zero-delta counterfactual."
        )
    else:
        influence = ProvenanceInfluenceStatus.INDETERMINATE
        usage_summary = "projected_unit_cost was consumed, but baseline unit_cost was unavailable for delta check."

    return AgentContribution(
        agent="commodity",
        source_record_id=cost_estimate_ref_id,
        source_table="commodity.cost_estimate",
        source_status=source_status,
        source_checksum_or_fingerprint=source_checksum,
        source_observed_at=source_observed_at,
        secondary_source_record=secondary_record,
        link_status=ProvenanceLinkStatus.LINKED if linked else ProvenanceLinkStatus.NOT_LINKED,
        source_availability=availability,
        consumption_status=(
            ProvenanceConsumptionStatus.CONSUMED if consumed else ProvenanceConsumptionStatus.NOT_CONSUMED
        ),
        influence_status=influence,
        influence_scope=influence_scope,
        findings=findings,
        evidence_refs=evidence_refs,
        rationale=rationale,
        consumed_fields=consumed_fields,
        decision_usage={
            "evaluated_alternatives": [_alt_action(a) for a in alt_dicts if _alt_action(a)],
            "selected_action": selected_action,
            "unit_cost_delta": str(cost_delta) if cost_delta is not None else None,
            "triggered_reason_codes": triggered_codes,
            "baseline_margin_floor_codes": baseline_margin_floor_codes,
            "agent_triggered_escalation": False,
            "summary": usage_summary,
        },
        missing_fields=sorted(set(missing_fields)),
    ).model_dump(mode="json")


def _build_promotion_contribution(
    *,
    ref_id: str | None,
    source_meta: Mapping[str, Any] | None,
    selected_action: str,
    reason_codes: list[str],
    alt_dicts: list[dict[str, Any]],
) -> dict[str, Any]:
    linked = ref_id is not None
    meta = dict(source_meta) if isinstance(source_meta, Mapping) else None
    availability = _source_availability_from_meta(linked=linked, meta=meta, is_v1=False)
    promo_action = _as_str(meta.get("action")) if meta is not None else None
    promo_consumed = linked and any(
        _alt_action(a) == "PROMOTE" for a in alt_dicts
    )
    promo_selected = selected_action == "PROMOTE"
    promo_vetoed = promo_action in ("VETO_MARGIN", "VETO_STOCK", "VETO_POLICY")
    influence_scope: list[ProvenanceInfluenceScope] = []
    if promo_selected:
        influence = ProvenanceInfluenceStatus.INFLUENTIAL
        influence_scope = [ProvenanceInfluenceScope.EVALUATED_ALTERNATIVES, ProvenanceInfluenceScope.SELECTED_ACTION]
        usage_summary = f"Promotion evidence evaluated and selected {selected_action}."
    elif promo_consumed:
        influence = ProvenanceInfluenceStatus.INFLUENTIAL
        influence_scope = [ProvenanceInfluenceScope.EVALUATED_ALTERNATIVES]
        usage_summary = f"Promotion alternative evaluated; final action remained {selected_action}."
    elif promo_vetoed:
        influence = ProvenanceInfluenceStatus.NO_MEASURABLE_DELTA
        influence_scope = [ProvenanceInfluenceScope.CONSTRAINTS]
        usage_summary = f"Upstream promotion action {promo_action} blocked actionable PROMOTE option."
    else:
        influence = ProvenanceInfluenceStatus.NOT_ASSESSED
        usage_summary = "Promotion evidence linked without evaluated PROMOTE alternative."
    findings: dict[str, Any] = {}
    if meta is not None:
        for k in (
            "campaign_ref", "campaign_revision", "action", "currency", "store_scope",
            "window_start", "window_end", "regular_price", "promo_price",
            "net_contribution", "delta_vs_baseline", "incremental_fixed_cost",
            "funding_applied", "expected_demand_units", "available_stock_units",
            "fulfilled_units", "requires_escalation",
        ):
            if meta.get(k) is not None:
                findings[k] = meta[k]
    return AgentContribution(
        agent="promotion",
        source_record_id=ref_id,
        source_table="promotion.recommendation",
        source_status=_as_str(meta.get("source_status")) if meta is not None else None,
        source_checksum_or_fingerprint=_as_str(meta.get("content_checksum")) if meta is not None else None,
        source_observed_at=_as_str(meta.get("business_date")) if meta is not None else None,
        secondary_source_record=None,
        link_status=ProvenanceLinkStatus.LINKED if linked else ProvenanceLinkStatus.NOT_LINKED,
        source_availability=availability,
        consumption_status=(
            ProvenanceConsumptionStatus.CONSUMED if promo_consumed else ProvenanceConsumptionStatus.NOT_CONSUMED
        ),
        influence_status=influence,
        influence_scope=influence_scope,
        findings=findings,
        evidence_refs=[{"kind": "PROMOTION_RECOMMENDATION", "recommendation_id": ref_id}] if ref_id else [],
        rationale=None,
        consumed_fields=["promo_price", "expected_demand_units", "incremental_fixed_cost", "funding_applied"] if promo_consumed else [],
        decision_usage={
            "evaluated_alternatives": ["PROMOTE"] if promo_consumed else [],
            "selected_action": selected_action,
            "selected_from_agent_option": promo_selected,
            "upstream_promotion_action": promo_action,
            "triggered_reason_codes": [c for c in reason_codes if "PROMOTION" in c],
            "summary": usage_summary,
        },
        missing_fields=[],
    ).model_dump(mode="json")


def build_agent_contributions_v2(
    *,
    snapshot: Mapping[str, Any],
    alternatives: Sequence[Any],
    selected_action: str,
    reason_codes: Sequence[str],
    stock_feasible: bool | None,
    escalation_required: bool,
    competitive_source: Mapping[str, Any] | None = None,
    inventory_source: Mapping[str, Any] | None = None,
    commodity_source: Mapping[str, Any] | None = None,
    commodity_recommendation_source: Mapping[str, Any] | None = None,
    promotion_source: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Build deterministic canonical v2 `agent_contributions` list at decision creation time."""
    alt_dicts = _as_alt_dicts(alternatives)
    codes = [str(c) for c in (reason_codes or ())]
    comp_ref = _as_str(snapshot.get("competitive_ref_id"))
    inv_ref = _as_str(snapshot.get("inventory_ref_id"))
    comm_ref = _as_str(snapshot.get("commodity_ref_id"))
    promo_ref = _as_str(snapshot.get("promotion_ref_id"))

    out = [
        _build_competitive_contribution(
            ref_id=comp_ref,
            source_meta=competitive_source,
            source_meta_invalid=False,
            snapshot=snapshot,
            alt_dicts=alt_dicts,
            selected_action=selected_action,
            reason_codes=codes,
            escalation_required=escalation_required,
            is_v1=False,
        ),
        _build_inventory_contribution(
            ref_id=inv_ref,
            source_meta=inventory_source,
            source_meta_invalid=False,
            snapshot=snapshot,
            alt_dicts=alt_dicts,
            selected_action=selected_action,
            reason_codes=codes,
            stock_feasible=stock_feasible,
            escalation_required=escalation_required,
            is_v1=False,
        ),
        _build_commodity_contribution(
            cost_estimate_ref_id=comm_ref,
            source_meta=commodity_source,
            source_meta_invalid=False,
            comm_rec_meta=commodity_recommendation_source,
            snapshot=snapshot,
            alt_dicts=alt_dicts,
            selected_action=selected_action,
            reason_codes=codes,
            is_v1=False,
        ),
    ]
    if promo_ref is not None or promotion_source is not None:
        out.append(_build_promotion_contribution(
            ref_id=promo_ref,
            source_meta=promotion_source,
            selected_action=selected_action,
            reason_codes=codes,
            alt_dicts=alt_dicts,
        ))
    return out


def _malformed_contribution(agent: str, ref_id: str | None, reason: str) -> dict[str, Any]:
    return AgentContribution(
        agent=agent,  # type: ignore[arg-type]
        source_record_id=ref_id,
        source_table=SOURCE_TABLES[agent],  # type: ignore[arg-type]
        source_status=None,
        source_checksum_or_fingerprint=None,
        source_observed_at=None,
        secondary_source_record=None,
        link_status=ProvenanceLinkStatus.LINKED if ref_id else ProvenanceLinkStatus.NOT_LINKED,
        source_availability=ProvenanceSourceAvailability.MALFORMED,
        consumption_status=ProvenanceConsumptionStatus.NOT_CONSUMED,
        influence_status=ProvenanceInfluenceStatus.NOT_ASSESSED,
        influence_scope=[],
        findings={},
        evidence_refs=[],
        rationale=None,
        consumed_fields=[],
        decision_usage={
            "evaluated_alternatives": [],
            "selected_action": None,
            "triggered_reason_codes": [],
            "summary": f"Malformed provenance payload: {reason}",
        },
        missing_fields=["valid_agent_contribution_structure"],
    ).model_dump(mode="json")


def normalize_agent_contributions_from_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Derive API provenance fields purely from persisted `commercial.recommendation` row.

    Supports:
    - v2 snapshots (`snapshot_schema_version == "2.0"` with persisted `agent_contributions`)
    - historical v1 snapshots (no live DB lookups, honest `missing_fields`)
    - malformed snapshots (fail-safe `MALFORMED`, never raises)
    """
    comp_ref = _as_str(row.get("competitive_ref_id"))
    inv_ref = _as_str(row.get("inventory_ref_id"))
    comm_ref = _as_str(row.get("commodity_ref_id"))
    refs = {"competitive": comp_ref, "inventory": inv_ref, "commodity": comm_ref}

    raw_snap = row.get("evidence_snapshot")
    snap = _as_dict(raw_snap)
    if snap is None:
        diag = "evidence_snapshot is not a valid JSON object"
        return {
            "snapshot_schema_version": "unknown",
            "provenance_diagnostics": [diag],
            "agent_contributions": [
                _malformed_contribution(a, refs[a], diag)
                for a in AGENT_ORDER
            ],
        }

    schema_ver = _as_str(snap.get("snapshot_schema_version"))
    if schema_ver == EVIDENCE_SNAPSHOT_SCHEMA_V2:
        raw_contribs = snap.get("agent_contributions")
        if not isinstance(raw_contribs, list):
            diag = "v2 agent_contributions is not a list"
            return {
                "snapshot_schema_version": EVIDENCE_SNAPSHOT_SCHEMA_V2,
                "provenance_diagnostics": [diag],
                "agent_contributions": [
                    _malformed_contribution(a, refs[a], diag)
                    for a in AGENT_ORDER
                ],
            }
        by_agent: dict[str, dict[str, Any]] = {}
        malformed_errors: dict[str, str] = {}
        diagnostics: list[str] = []
        for idx, item in enumerate(raw_contribs):
            if not isinstance(item, Mapping):
                diagnostics.append(f"agent_contributions[{idx}] is not a JSON object")
                continue
            agent_name = item.get("agent")
            if agent_name not in SOURCE_TABLES:
                diagnostics.append(f"agent_contributions[{idx}] has unknown agent {agent_name!r}")
                continue
            if agent_name in by_agent or agent_name in malformed_errors:
                diagnostics.append(f"duplicate agent_contributions entry for {agent_name!r}")
                malformed_errors[agent_name] = f"duplicate entry for {agent_name!r}"
                by_agent.pop(agent_name, None)
                continue
            try:
                validated = AgentContribution.model_validate(dict(item))
                by_agent[agent_name] = validated.model_dump(mode="json")
            except Exception as exc:
                err_msg = str(exc)
                malformed_errors[agent_name] = err_msg
                diagnostics.append(f"invalid agent_contributions entry for {agent_name!r}: {err_msg}")
        out: list[dict[str, Any]] = []
        for agent_name in AGENT_ORDER:
            if agent_name in by_agent:
                entry = dict(by_agent[agent_name])
                if diagnostics:
                    usage = dict(entry.get("decision_usage") or {})
                    usage["provenance_diagnostics"] = list(diagnostics)
                    entry["decision_usage"] = usage
                out.append(entry)
            elif agent_name in malformed_errors:
                entry = _malformed_contribution(agent_name, refs[agent_name], malformed_errors[agent_name])
                usage = dict(entry.get("decision_usage") or {})
                usage["provenance_diagnostics"] = list(diagnostics)
                entry["decision_usage"] = usage
                out.append(entry)
            else:
                missing_diag = f"missing {agent_name} entry in v2 snapshot"
                diagnostics.append(missing_diag)
                entry = _malformed_contribution(agent_name, refs[agent_name], missing_diag)
                usage = dict(entry.get("decision_usage") or {})
                usage["provenance_diagnostics"] = list(diagnostics)
                entry["decision_usage"] = usage
                out.append(entry)
        # Preserve optional 4th promotion entry when present in v2 snapshot (never fabricate on legacy 3-agent rows!)
        if "promotion" in by_agent:
            entry = dict(by_agent["promotion"])
            if diagnostics:
                usage = dict(entry.get("decision_usage") or {})
                usage["provenance_diagnostics"] = list(diagnostics)
                entry["decision_usage"] = usage
            out.append(entry)
        elif "promotion" in malformed_errors:
            entry = _malformed_contribution("promotion", _as_str(snap.get("promotion_ref_id")), malformed_errors["promotion"])
            out.append(entry)
        return {
            "snapshot_schema_version": EVIDENCE_SNAPSHOT_SCHEMA_V2,
            "provenance_diagnostics": diagnostics,
            "agent_contributions": out,
        }

    # Historical v1 snapshot (or empty/unversioned snapshot)
    selected_action = str(row.get("selected_action") or "")
    alt_dicts = _as_alt_dicts(row.get("alternatives"))
    raw_codes = row.get("reason_codes")
    reason_codes = [str(c) for c in raw_codes] if isinstance(raw_codes, Sequence) and not isinstance(raw_codes, (str, bytes)) else []
    stock_feasible = row.get("stock_feasible") if isinstance(row.get("stock_feasible"), bool) else None
    escalation_required = bool(row.get("escalation_required", False))

    return {
        "snapshot_schema_version": schema_ver or "1.0",
        "provenance_diagnostics": [],
        "agent_contributions": [
            _build_competitive_contribution(
                ref_id=comp_ref,
                source_meta=None,
                source_meta_invalid=False,
                snapshot=snap,
                alt_dicts=alt_dicts,
                selected_action=selected_action,
                reason_codes=reason_codes,
                escalation_required=escalation_required,
                is_v1=True,
            ),
            _build_inventory_contribution(
                ref_id=inv_ref,
                source_meta=None,
                source_meta_invalid=False,
                snapshot=snap,
                alt_dicts=alt_dicts,
                selected_action=selected_action,
                reason_codes=reason_codes,
                stock_feasible=stock_feasible,
                escalation_required=escalation_required,
                is_v1=True,
            ),
            _build_commodity_contribution(
                cost_estimate_ref_id=comm_ref,
                source_meta=None,
                source_meta_invalid=False,
                comm_rec_meta=None,
                snapshot=snap,
                alt_dicts=alt_dicts,
                selected_action=selected_action,
                reason_codes=reason_codes,
                is_v1=True,
            ),
        ],
    }
