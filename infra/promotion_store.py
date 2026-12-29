"""PostgreSQL persistence store for Promotion Optimization Agent (Phase 5-R2).

Fixes:
- Consistent lock ordering everywhere: category advisory lock -> lock_skus -> recommendation FOR UPDATE.
- Reserves budget ONLY for actionable proposals (PROPOSE_PROMOTION / ESCALATE_REVIEW), using
  budget_exposure (fixed + markdown) and enforcing category ceiling atomically.
- Semantic idempotency check on key reuse (exact replay returns ID; mismatch raises conflict).
- Supersession ONLY affects overlapping/conflicting scopes & windows (never unrelated campaigns).
- Re-checks category budget & competing campaigns under lock during approval.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
import hashlib
import json
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Connection, text

from contracts.events import (
    EventEnvelope,
    PromotionEscalationRequiredPayload,
    PromotionRecommendationCreatedPayload,
    PromotionRecommendationDecidedPayload,
)
from contracts.promotion import PromotionAction, PromotionRecommendation
from engines.promotion import _scopes_overlap, load_promotion_policy
from infra import audit as audit_mod
from infra.events import publish_event
from infra.inventory_store import lock_skus

PRODUCER_ID = "promotion_optimization_agent.v1"
_ACTIONABLE_ACTIONS = frozenset({PromotionAction.PROPOSE_PROMOTION.value, PromotionAction.ESCALATE_REVIEW.value})


class PromotionConflictError(ValueError):
    """Raised on stale checksum, idempotency conflict, budget breach, or invalid status."""

    def __init__(self, code: str, message: str, *, reason_codes: list[str] | None = None):
        super().__init__(message)
        self.code = code
        self.reason_codes = reason_codes or [code]


def _lock_store_world(conn: Connection, world_version: str) -> None:
    conn.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
        {"k": f"store_world:{world_version}"},
    )


def _lock_category(conn: Connection, world_version: str, scenario_id: str, category: str) -> None:
    key_bytes = hashlib.sha256(f"promo_cat:{world_version}:{scenario_id}:{category}".encode("utf-8")).digest()
    lock_id = int.from_bytes(key_bytes[:8], "big", signed=True)
    conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": lock_id})


def _category_budget_limit() -> Decimal:
    pol, _ = load_promotion_policy()
    return Decimal(str(pol["assumptions"]["PR-06_default_category_budget_gbp"]["value"]))


def _rec_budget_exposure(rec: PromotionRecommendation) -> Decimal:
    selected = [a for a in rec.alternatives if a.is_selected]
    if len(selected) != 1 or not selected[0].eligible:
        raise ValueError("EXPECTED_ONE_ELIGIBLE_SELECTION")
    winner = selected[0]
    if (winner.sku, winner.category, winner.store_scope, winner.window) != (
        rec.sku, rec.category, rec.store_scope, rec.window
    ):
        raise ValueError("SELECTED_SCOPE_MISMATCH")
    return winner.economics.budget_exposure


def persist_agent_run(
    conn: Connection,
    *,
    run_id: UUID,
    agent_version: str,
    world_version: str,
    scenario_id: str,
    business_date,
    policy_version: str,
    policy_digest: str,
    status: str,
    recommendation_count: int = 1,
) -> None:
    conn.execute(text("""
        INSERT INTO promotion.agent_run (
            run_id, agent_version, world_version, scenario_id, business_date,
            policy_version, policy_digest, status, recommendation_count
        ) VALUES (
            :rid, :av, :wv, :sc, :bd, :pv, :pd, :st, :rc
        )
        ON CONFLICT (run_id) DO NOTHING
    """), {
        "rid": run_id, "av": agent_version, "wv": world_version, "sc": scenario_id,
        "bd": business_date, "pv": policy_version, "pd": policy_digest, "st": status, "rc": recommendation_count,
    })


def persist_recommendation(
    conn: Connection,
    rec: PromotionRecommendation,
    *,
    idempotency_key: str,
    emit_outbox: bool = True,
    correlation_id: UUID | None = None,
    cycle_id: str | None = None,
    is_fixture: bool = False,
    source_inputs: dict[str, Any] | None = None,
) -> tuple[bool, UUID]:
    """Persist an immutable promotion recommendation and publish outbox events atomically."""
    # Canonical lock ordering: category -> sku
    _lock_category(conn, rec.world_version, rec.scenario_id, rec.category)
    lock_skus(conn, [rec.sku])

    existing = conn.execute(
        text("SELECT recommendation_id, evidence_fingerprint FROM promotion.recommendation WHERE idempotency_key = :ik"),
        {"ik": idempotency_key},
    ).mappings().first()
    if existing is not None:
        if str(existing["evidence_fingerprint"]) != rec.evidence_fingerprint:
            raise PromotionConflictError(
                "IDEMPOTENCY_CONTENT_CONFLICT",
                f"idempotency_key {idempotency_key} reused with differing evidence_fingerprint",
                reason_codes=["IDEMPOTENCY_CONFLICT"],
            )
        return False, existing["recommendation_id"]

    alts_json = json.dumps([a.model_dump(mode="json") for a in rec.alternatives])
    reasons_json = json.dumps(list(rec.reason_codes))
    ev_ids_json = json.dumps(list(rec.evidence_ids))

    conn.execute(text("""
        INSERT INTO promotion.recommendation (
            recommendation_id, run_id, world_version, scenario_id, campaign_ref, campaign_revision,
            category, sku, store_scope, business_date, knowledge_cutoff, window_start, window_end,
            action, recommended_discount_pct, recommended_promo_price, regular_price, currency,
            net_contribution, delta_vs_baseline, conservative_delta, upside_delta,
            break_even_units, first_strictly_profitable_units, available_stock_units,
            fulfilled_units, unmet_demand_units, funding_applied, incremental_fixed_cost,
            requires_escalation, reason_codes, alternatives_json, explanation,
            policy_version, policy_digest, calculation_version, evidence_ids,
            evidence_fingerprint, content_checksum, impact_classification, execution_status,
            status, idempotency_key, cycle_id, is_fixture, source_inputs_json
        ) VALUES (
            :id, :run_id, :wv, :sc, :cref, :crev,
            :cat, :sku, :scope, :bd, :kc, :ws, :we,
            :act, :dpct, :pprice, :rprice, :cur,
            :net, :delta, :cdelta, :udelta,
            :be, :fsp, :avail,
            :ful, :unmet, :fund, :fixed,
            :esc, CAST(:reasons AS jsonb), CAST(:alts AS jsonb), :expl,
            :pv, :pd, :cv, CAST(:evids AS jsonb),
            :evfp, :chk, 'ESTIMATE', 'DISABLED_NO_PROMOTION_EXECUTED',
            'PENDING', :ik, :cycle_id, :is_fix, CAST(:src_in AS jsonb)
        )
    """), {
        "id": rec.recommendation_id, "run_id": rec.run_id, "wv": rec.world_version,
        "sc": rec.scenario_id, "cref": rec.campaign_ref, "crev": rec.campaign_revision,
        "cat": rec.category, "sku": rec.sku, "scope": rec.store_scope,
        "bd": rec.business_date, "kc": rec.knowledge_cutoff,
        "ws": rec.window.start_date, "we": rec.window.end_date,
        "act": rec.action.value, "dpct": rec.recommended_discount_pct,
        "pprice": rec.recommended_promo_price, "rprice": rec.regular_price, "cur": rec.currency,
        "net": rec.net_contribution, "delta": rec.delta_vs_baseline,
        "cdelta": rec.conservative_delta, "udelta": rec.upside_delta,
        "be": rec.break_even_units, "fsp": rec.first_strictly_profitable_units,
        "avail": rec.available_stock_units, "ful": rec.fulfilled_units, "unmet": rec.unmet_demand_units,
        "fund": rec.funding_applied, "fixed": rec.incremental_fixed_cost,
        "esc": rec.requires_escalation, "reasons": reasons_json, "alts": alts_json, "expl": rec.explanation,
        "pv": rec.policy_version, "pd": rec.policy_digest, "cv": rec.calculation_version,
        "evids": ev_ids_json, "evfp": rec.evidence_fingerprint, "chk": rec.content_checksum, "ik": idempotency_key,
        "cycle_id": cycle_id,
        "is_fix": bool(is_fixture),
        "src_in": json.dumps(source_inputs, default=str) if source_inputs is not None else None,
    })

    # Reserve provisional budget ONLY for actionable promotions (never for vetoes or RETAIN_BASELINE)
    if rec.action.value in _ACTIONABLE_ACTIONS:
        exposure = _rec_budget_exposure(rec)
        if exposure > Decimal("0"):
            conn.execute(text("""
                INSERT INTO promotion.budget_reservation (
                    reservation_id, recommendation_id, category, world_version, scenario_id,
                    reserved_amount, currency, status, expires_at, cycle_id
                ) VALUES (
                    :id, :rid, :cat, :wv, :sc, :amt, :cur, 'RESERVED', :exp, :cycle_id
                )
                ON CONFLICT (recommendation_id) DO NOTHING
            """), {
                "id": uuid4(), "rid": rec.recommendation_id, "cat": rec.category,
                "wv": rec.world_version, "sc": rec.scenario_id,
                "amt": exposure, "cur": rec.currency,
                "exp": datetime.now(UTC) + timedelta(days=7),
                "cycle_id": cycle_id,
            })

    audit_mod.append(
        conn,
        PRODUCER_ID,
        "promotion.recommendation.created",
        f"promotion_recommendation:{rec.recommendation_id}",
        {
            "sku": rec.sku,
            "action": rec.action.value,
            "delta_vs_baseline": str(rec.delta_vs_baseline),
            "checksum": rec.content_checksum,
            "execution_status": "DISABLED_NO_PROMOTION_EXECUTED",
        },
    )

    if emit_outbox:
        now = datetime.now(UTC)
        corr = correlation_id or rec.run_id
        occ = max(rec.knowledge_cutoff, datetime(rec.business_date.year, rec.business_date.month, rec.business_date.day, tzinfo=UTC))
        env = EventEnvelope(
            event_id=uuid4(),
            event_type="promotion.recommendation.created.v1",
            producer=PRODUCER_ID,
            aggregate_type="promotion_recommendation",
            aggregate_id=str(rec.recommendation_id),
            aggregate_version=1,
            occurred_at=occ,
            available_at=max(now, occ),
            correlation_id=corr,
            idempotency_key=f"promo:created:{rec.recommendation_id}",
            world_version=rec.world_version,
            scenario_id=rec.scenario_id,
            scope_key=f"{rec.sku}:{rec.store_scope}",
            evidence_fingerprint=rec.evidence_fingerprint,
            payload=PromotionRecommendationCreatedPayload(
                recommendation_id=rec.recommendation_id,
                campaign_ref=rec.campaign_ref,
                campaign_revision=rec.campaign_revision,
                sku=rec.sku,
                category=rec.category,
                store_scope=rec.store_scope,
                action=rec.action.value,
                recommended_discount_pct=rec.recommended_discount_pct,
                recommended_promo_price=rec.recommended_promo_price,
                net_contribution=rec.net_contribution,
                delta_vs_baseline=rec.delta_vs_baseline,
                conservative_delta=rec.conservative_delta,
                requires_escalation=rec.requires_escalation,
                evidence_fingerprint=rec.evidence_fingerprint,
                content_checksum=rec.content_checksum,
            ),
        )
        publish_event(conn, env)
        if rec.requires_escalation:
            esc_env = EventEnvelope(
                event_id=uuid4(),
                event_type="promotion.escalation_required.v1",
                producer=PRODUCER_ID,
                aggregate_type="promotion_escalation",
                aggregate_id=str(rec.recommendation_id),
                aggregate_version=1,
                occurred_at=env.occurred_at,
                available_at=env.available_at,
                correlation_id=corr,
                causation_id=env.event_id,
                idempotency_key=f"promo:esc:{rec.recommendation_id}",
                world_version=rec.world_version,
                scenario_id=rec.scenario_id,
                scope_key=f"{rec.sku}:{rec.store_scope}",
                evidence_fingerprint=rec.evidence_fingerprint,
                payload=PromotionEscalationRequiredPayload(
                    recommendation_id=rec.recommendation_id,
                    sku=rec.sku,
                    store_scope=rec.store_scope,
                    reason_codes=rec.reason_codes,
                    delta_vs_baseline=rec.delta_vs_baseline,
                    incremental_fixed_cost=rec.incremental_fixed_cost,
                ),
            )
            publish_event(conn, esc_env)

    return True, rec.recommendation_id


def supersede_pending_recommendations(
    conn: Connection,
    *,
    world_version: str,
    scenario_id: str,
    sku: str,
    store_scope: str,
    exclude_recommendation_id: UUID,
    window_start=None,
    window_end=None,
    cooldown_days: int = 14,
) -> int:
    """Supersede only overlapping/conflicting pending recommendations and release their budget holds."""
    rows = conn.execute(text("""
        SELECT recommendation_id, store_scope, window_start, window_end
        FROM promotion.recommendation
        WHERE world_version = :wv AND scenario_id = :sc
          AND sku = :sku
          AND status = 'PENDING'
          AND recommendation_id <> :excl
    """), {"wv": world_version, "sc": scenario_id, "sku": sku, "excl": exclude_recommendation_id}).mappings().all()

    count = 0
    for r in rows:
        if not _scopes_overlap(store_scope, str(r["store_scope"])):
            continue
        if window_start is not None and window_end is not None:
            ws_old, we_old = r["window_start"], r["window_end"]
            disjoint = (we_old <= window_start and (window_start - we_old).days >= cooldown_days) or (
                window_end <= ws_old and (ws_old - window_end).days >= cooldown_days
            )
            if disjoint:
                continue
        conn.execute(
            text("UPDATE promotion.recommendation SET status = 'SUPERSEDED' WHERE recommendation_id = :id"),
            {"id": r["recommendation_id"]},
        )
        conn.execute(
            text("UPDATE promotion.budget_reservation SET status = 'RELEASED', updated_at = now() WHERE recommendation_id = :id AND status = 'RESERVED'"),
            {"id": r["recommendation_id"]},
        )
        count += 1
    return count


def record_decision(
    conn: Connection,
    *,
    recommendation_id: UUID,
    decision: str,
    decided_by: str,
    decided_role: str,
    reason: str,
    shown_checksum: str,
    acknowledged_estimate: bool,
    acknowledged_risks: bool,
    emit_outbox: bool = True,
) -> dict[str, Any]:
    """Atomically validate checksum/role/budget/status under canonical lock order and persist one decision."""
    if decision not in ("APPROVED", "REJECTED"):
        raise ValueError(f"invalid decision: {decision}")
    trimmed_reason = reason.strip()
    if len(trimmed_reason) < 3:
        raise ValueError("reason must be at least 3 non-whitespace characters")

    # Read routing keys without row lock first to preserve canonical lock order:
    # category -> sku -> store_world (when ALL) -> planning_cycle FOR UPDATE -> rec FOR UPDATE
    meta = conn.execute(
        text("SELECT world_version, scenario_id, category, sku, store_scope FROM promotion.recommendation WHERE recommendation_id = :id"),
        {"id": recommendation_id},
    ).mappings().first()
    if meta is None:
        raise LookupError(f"promotion recommendation {recommendation_id} not found")

    _lock_category(conn, str(meta["world_version"]), str(meta["scenario_id"]), str(meta["category"]))
    lock_skus(conn, [str(meta["sku"])])
    if str(meta["store_scope"]).upper() == "ALL":
        _lock_store_world(conn, str(meta["world_version"]))

    row = conn.execute(
        text("SELECT * FROM promotion.recommendation WHERE recommendation_id = :id FOR UPDATE"),
        {"id": recommendation_id},
    ).mappings().first()
    if row is None:
        raise LookupError(f"promotion recommendation {recommendation_id} not found")

    if row["status"] != "PENDING":
        raise PromotionConflictError(
            "ALREADY_DECIDED_OR_SUPERSEDED",
            f"recommendation status is {row['status']}, cannot transition to {decision}",
            reason_codes=[f"STATUS_{row['status']}"],
        )
    if str(row["content_checksum"]) != shown_checksum:
        raise PromotionConflictError(
            "CHECKSUM_MISMATCH",
            "shown_checksum does not match persisted recommendation content_checksum",
            reason_codes=["CHECKSUM_MISMATCH", "REGENERATION_OR_REFRESH_REQUIRED"],
        )
    if decision == "APPROVED" and row["requires_escalation"] and decided_role != "category_director":
        raise PermissionError("category_director role required to approve escalated promotion recommendation")

    if decision == "APPROVED" and row.get("is_fixture"):
        raise PromotionConflictError(
            "FIXTURE_RECOMMENDATION_NOT_APPROVABLE",
            "synthetic fixture recommendations can never be operationally approved",
            reason_codes=["FIXTURE_ISOLATION", "NON_OPERATIONAL_RECOMMENDATION"],
        )

    if decision == "APPROVED" and row["action"] in _ACTIONABLE_ACTIONS:
        pol, cur_pol_digest = load_promotion_policy()
        cooldown_days = int(pol["assumptions"]["PR-04_cooldown_days"]["value"])
        allow_stack = bool(pol["assumptions"]["PR-05_allow_stacking_with_price_match"]["value"])

        # Recheck policy digest at approval time
        if str(row["policy_digest"]) != cur_pol_digest:
            raise PromotionConflictError(
                "STALE_POLICY_DIGEST",
                "promotion policy has changed since recommendation creation",
                reason_codes=["STALE_POLICY_DIGEST", "REGENERATION_OR_REFRESH_REQUIRED"],
            )

        # Recheck campaign window validity
        ws, we = row["window_start"], row["window_end"]
        if we <= ws:
            raise PromotionConflictError(
                "INVALID_CAMPAIGN_WINDOW",
                f"invalid campaign window [{ws}, {we})",
                reason_codes=["INVALID_CAMPAIGN_WINDOW"],
            )

        # Check newer competing campaign for OVERLAPPING store scope and window/cooldown only.
        # Non-overlapping later windows (gap >= cooldown_days) MUST NOT stale an earlier one!
        other_rows = conn.execute(text("""
            SELECT recommendation_id, store_scope, window_start, window_end, status, created_at
            FROM promotion.recommendation
            WHERE world_version = :wv AND scenario_id = :sc
              AND sku = :sku AND recommendation_id <> :id
              AND (created_at > :cat OR status = 'APPROVED')
        """), {
            "wv": row["world_version"], "sc": row["scenario_id"],
            "sku": row["sku"], "cat": row["created_at"], "id": recommendation_id,
        }).mappings().all()
        for other in other_rows:
            if not _scopes_overlap(str(row["store_scope"]), str(other["store_scope"])):
                continue
            ws_o, we_o = other["window_start"], other["window_end"]
            disjoint = (we_o <= ws and (ws - we_o).days >= cooldown_days) or (
                we <= ws_o and (ws_o - we).days >= cooldown_days
            )
            if disjoint:
                continue
            raise PromotionConflictError(
                "STALE_SUPERSEDED_BY_NEWER_CAMPAIGN",
                "an overlapping newer or approved campaign exists for this SKU, store scope, and cooldown window",
                reason_codes=["STALE_EVIDENCE", "COMPETING_CAMPAIGN_EXISTS"],
            )

        # Recheck active competitive price-match conflict if stacking is disallowed
        if not allow_stack:
            bdate = row["business_date"]
            active_pm = conn.execute(text("""
                SELECT proposal->>'recommended_option' AS opt
                FROM recs.recommendation
                WHERE agent = 'competitive'
                  AND scope->>'sku' = :sku
                  AND split_part(data_snapshot_id, '@', 1) = :wv
                  AND as_of_date <= :bd
                  AND status IN ('PENDING', 'APPROVED')
                  AND (expires_at IS NULL OR expires_at > :cutoff)
                ORDER BY as_of_date DESC, created_at DESC, id
                LIMIT 1
            """), {
                "sku": row["sku"],
                "wv": row["world_version"],
                "bd": bdate,
                "cutoff": datetime(bdate.year, bdate.month, bdate.day, 23, 59, 59, tzinfo=UTC),
            }).scalar()
            if str(active_pm or "").upper() in ("MATCH", "BEAT"):
                raise PromotionConflictError(
                    "STALE_PRICE_MATCH_CONFLICT",
                    "active competitive price-match conflicts with promotion stacking policy",
                    reason_codes=["STALE_EVIDENCE", "PRICE_MATCH_STACKING_BLOCKED"],
                )

        # Fail closed on absent, released, expired, currency-mismatched, or underfunded budget reservation!
        res_row = conn.execute(
            text("SELECT reserved_amount, currency, status, expires_at FROM promotion.budget_reservation WHERE recommendation_id = :id FOR UPDATE"),
            {"id": recommendation_id},
        ).mappings().first()
        if res_row is None:
            raise PromotionConflictError(
                "MISSING_BUDGET_RESERVATION",
                "actionable promotion cannot be approved without an active budget reservation",
                reason_codes=["MISSING_BUDGET_RESERVATION", "REGENERATION_OR_REFRESH_REQUIRED"],
            )
        if res_row["status"] != "RESERVED":
            raise PromotionConflictError(
                f"RESERVATION_{res_row['status']}",
                f"budget reservation is {res_row['status']}, cannot approve",
                reason_codes=[f"RESERVATION_{res_row['status']}", "REGENERATION_OR_REFRESH_REQUIRED"],
            )
        if res_row["expires_at"] <= datetime.now(UTC):
            raise PromotionConflictError(
                "RESERVATION_EXPIRED",
                "budget reservation has expired; regenerate campaign plan",
                reason_codes=["RESERVATION_EXPIRED", "REGENERATION_OR_REFRESH_REQUIRED"],
            )
        if str(res_row["currency"]) != str(row["currency"]):
            raise PromotionConflictError(
                "RESERVATION_CURRENCY_MISMATCH",
                "reservation currency does not match recommendation currency",
                reason_codes=["RESERVATION_CURRENCY_MISMATCH"],
            )

        # Verify reserved_amount matches the selected eligible alternative's budget_exposure
        raw_alts = row["alternatives_json"]
        if isinstance(raw_alts, str):
            raw_alts = json.loads(raw_alts)
        selected_alts = [a for a in (raw_alts or []) if isinstance(a, dict) and a.get("is_selected")]
        if len(selected_alts) != 1 or not selected_alts[0].get("eligible"):
            raise PromotionConflictError(
                "INVALID_SELECTED_ALTERNATIVE",
                "actionable promotion must contain exactly one eligible selected alternative",
                reason_codes=["INVALID_SELECTED_ALTERNATIVE", "REGENERATION_OR_REFRESH_REQUIRED"],
            )
        expected_exposure = Decimal(str(selected_alts[0]["economics"]["budget_exposure"]))
        this_amt = Decimal(str(res_row["reserved_amount"]))
        if this_amt != expected_exposure:
            raise PromotionConflictError(
                "RESERVATION_AMOUNT_MISMATCH",
                f"reserved_amount {this_amt} != selected budget_exposure {expected_exposure}",
                reason_codes=["RESERVATION_AMOUNT_MISMATCH", "REGENERATION_OR_REFRESH_REQUIRED"],
            )

        # Section 4 / R02: Fail-closed authoritative DB revalidation at approval time.
        # Runs AFTER reservation expiry/amount checks so expired holds transition to EXPIRED cleanly.
        from agents.promotion.data import load_promotion_evidence

        cur_ev = load_promotion_evidence(
            conn,
            sku=str(row["sku"]),
            world_version=str(row["world_version"]),
            scenario_id=str(row["scenario_id"]),
            business_date=row["business_date"],
            knowledge_cutoff=datetime.now(UTC),
            store_scope=str(row["store_scope"]),
        )
        if not cur_ev.found:
            raise PromotionConflictError(
                "STALE_PRODUCT_MISSING",
                "authoritative product record is missing; actionable promotion cannot be approved",
                reason_codes=["STALE_EVIDENCE", "PRODUCT_NOT_FOUND", "REGENERATION_OR_REFRESH_REQUIRED"],
            )
        if cur_ev.category != str(row["category"]):
            raise PromotionConflictError(
                "STALE_CATEGORY_MISMATCH",
                f"product category changed from {row['category']} to {cur_ev.category}",
                reason_codes=["STALE_EVIDENCE", "CATEGORY_MISMATCH", "REGENERATION_OR_REFRESH_REQUIRED"],
            )
        if cur_ev.regular_price is None or cur_ev.unit_cost is None:
            raise PromotionConflictError(
                "STALE_PRICE_COST_MISSING",
                "authoritative price or cost evidence is missing at approval time",
                reason_codes=["STALE_EVIDENCE", "PRICE_COST_MISSING", "REGENERATION_OR_REFRESH_REQUIRED"],
            )
        # Section 2 (R3A.1) / V2: Strict typed financial source-input contract at exact 4dp precision.
        from contracts.promotion_source import SourceInputsValidationError, validate_financial_source_inputs

        raw_src_in = row.get("source_inputs_json")
        if isinstance(raw_src_in, str):
            raw_src_in = json.loads(raw_src_in)
        try:
            src_valid = validate_financial_source_inputs(
                raw_src_in,
                expected_currency=str(row["currency"]).strip(),
                expected_regular_price=Decimal(str(row["regular_price"])),
                expected_promo_price=Decimal(str(row["recommended_promo_price"])),
                expected_funding_applied=Decimal(str(row["funding_applied"])),
                expected_fulfilled_units=int(row["fulfilled_units"]),
                is_historical=True,
            )
        except SourceInputsValidationError as exc:
            raise PromotionConflictError(exc.code, exc.message, reason_codes=exc.reason_codes) from exc

        q4 = Decimal("0.0001")
        if str(cur_ev.currency).strip() != str(row["currency"]).strip():
            raise PromotionConflictError(
                "STALE_CURRENCY_MISMATCH",
                f"currency changed from {row['currency']} to {cur_ev.currency}",
                reason_codes=["STALE_EVIDENCE", "CURRENCY_MISMATCH", "REGENERATION_OR_REFRESH_REQUIRED"],
            )
        if Decimal(str(cur_ev.regular_price)).quantize(q4) != src_valid.regular_price:
            raise PromotionConflictError(
                "STALE_REGULAR_PRICE_CHANGED",
                f"regular price changed from {src_valid.regular_price} to {cur_ev.regular_price}",
                reason_codes=["STALE_EVIDENCE", "REGULAR_PRICE_CHANGED", "REGENERATION_OR_REFRESH_REQUIRED"],
            )
        if Decimal(str(cur_ev.unit_cost)).quantize(q4) != src_valid.unit_cost:
            raise PromotionConflictError(
                "STALE_UNIT_COST_CHANGED",
                f"unit cost changed from {src_valid.unit_cost} to {cur_ev.unit_cost}",
                reason_codes=["STALE_EVIDENCE", "UNIT_COST_CHANGED", "REGENERATION_OR_REFRESH_REQUIRED"],
            )

        # D02 (R3B): Symmetric nullable funding cap comparison (NULL -> value AND value -> NULL!).
        sel_fid = src_valid.funding_id
        if sel_fid:
            matching_ft = next((ft for ft in cur_ev.funding_terms if str(ft.funding_id) == str(sel_fid) and ft.verified), None)
            if matching_ft is None:
                raise PromotionConflictError(
                    "STALE_FUNDING_EVIDENCE",
                    f"selected funding term {sel_fid} is withdrawn, expired, or no longer verified",
                    reason_codes=["STALE_EVIDENCE", "FUNDING_WITHDRAWN_OR_EXPIRED", "REGENERATION_OR_REFRESH_REQUIRED"],
                )
            if Decimal(str(matching_ft.per_unit_funding)).quantize(q4) != src_valid.funding_per_unit:
                raise PromotionConflictError(
                    "STALE_FUNDING_EVIDENCE",
                    f"funding per-unit changed from {src_valid.funding_per_unit} to {matching_ft.per_unit_funding}",
                    reason_codes=["STALE_EVIDENCE", "FUNDING_TERMS_CHANGED", "REGENERATION_OR_REFRESH_REQUIRED"],
                )
            norm_ref_fcap = str(src_valid.funding_cap) if src_valid.funding_cap is not None else None
            cur_fcap = str(Decimal(str(matching_ft.cap_amount)).quantize(q4)) if matching_ft.cap_amount is not None else None
            if norm_ref_fcap != cur_fcap:
                raise PromotionConflictError(
                    "STALE_FUNDING_EVIDENCE",
                    f"funding cap changed from {norm_ref_fcap} to {cur_fcap}",
                    reason_codes=["STALE_EVIDENCE", "FUNDING_TERMS_CHANGED", "REGENERATION_OR_REFRESH_REQUIRED"],
                )
        if (
            not cur_ev.stock_complete
            or cur_ev.available_stock_units is None
            or cur_ev.available_stock_units < int(row["available_stock_units"])
        ):
            raise PromotionConflictError(
                "STALE_INVENTORY_EVIDENCE",
                "authoritative inventory evidence is missing, incomplete, or below recommended stock",
                reason_codes=["STALE_EVIDENCE", "INVENTORY_REDUCED_OR_MISSING", "REGENERATION_OR_REFRESH_REQUIRED"],
            )

        # Enforce shared category budget ceiling across APPROVED commitments (cycle-aware, FOR UPDATE!)
        cycle_id = row.get("cycle_id")
        if cycle_id is not None:
            cyc_row = conn.execute(text("""
                SELECT cycle_id, world_version, scenario_id, category, currency, budget_limit, status
                FROM promotion.planning_cycle
                WHERE cycle_id = :cid
                FOR UPDATE
            """), {"cid": cycle_id}).mappings().first()
            if cyc_row is None:
                raise PromotionConflictError(
                    "MISSING_PLANNING_CYCLE",
                    f"mandatory planning cycle {cycle_id!r} not found",
                    reason_codes=["MISSING_PLANNING_CYCLE", "REGENERATION_OR_REFRESH_REQUIRED"],
                )
            if (
                str(cyc_row["world_version"]) != str(row["world_version"])
                or str(cyc_row["scenario_id"]) != str(row["scenario_id"])
                or str(cyc_row["category"]) != str(row["category"])
            ):
                raise PromotionConflictError(
                    "CYCLE_SCOPE_MISMATCH",
                    f"planning cycle {cycle_id!r} does not match recommendation scope",
                    reason_codes=["CYCLE_SCOPE_MISMATCH", "REGENERATION_OR_REFRESH_REQUIRED"],
                )
            if str(cyc_row["currency"]).strip() != str(row["currency"]).strip():
                raise PromotionConflictError(
                    "CYCLE_CURRENCY_MISMATCH",
                    f"planning cycle currency {cyc_row['currency']} != recommendation currency {row['currency']}",
                    reason_codes=["CYCLE_CURRENCY_MISMATCH", "REGENERATION_OR_REFRESH_REQUIRED"],
                )
            if str(cyc_row["status"]) != "ACTIVE":
                raise PromotionConflictError(
                    "CYCLE_CLOSED",
                    f"planning cycle {cycle_id!r} is {cyc_row['status']}, cannot approve",
                    reason_codes=["CYCLE_CLOSED", "REGENERATION_OR_REFRESH_REQUIRED"],
                )
            budget_limit = Decimal(str(cyc_row["budget_limit"]))
            approved_sum = conn.execute(text("""
                SELECT COALESCE(SUM(b.reserved_amount), 0)
                FROM promotion.budget_reservation b
                JOIN promotion.recommendation r ON r.recommendation_id = b.recommendation_id
                WHERE b.world_version = :wv AND b.scenario_id = :sc
                  AND b.category = :cat AND b.currency = :cur
                  AND b.cycle_id = :cid AND r.status = 'APPROVED'
            """), {
                "wv": row["world_version"], "sc": row["scenario_id"],
                "cat": row["category"], "cur": row["currency"], "cid": cycle_id,
            }).scalar() or Decimal("0")
        else:
            approved_sum = conn.execute(text("""
                SELECT COALESCE(SUM(b.reserved_amount), 0)
                FROM promotion.budget_reservation b
                JOIN promotion.recommendation r ON r.recommendation_id = b.recommendation_id
                WHERE b.world_version = :wv AND b.scenario_id = :sc
                  AND b.category = :cat AND b.currency = :cur
                  AND b.cycle_id IS NULL AND r.status = 'APPROVED'
            """), {
                "wv": row["world_version"], "sc": row["scenario_id"],
                "cat": row["category"], "cur": row["currency"],
            }).scalar() or Decimal("0")
            budget_limit = Decimal(str(pol["assumptions"]["PR-06_default_category_budget_gbp"]["value"]))
        if Decimal(str(approved_sum)) + this_amt > budget_limit:
            raise PromotionConflictError(
                "CATEGORY_BUDGET_EXCEEDED",
                f"approving requires {Decimal(str(approved_sum)) + this_amt} > limit {budget_limit}",
                reason_codes=["CATEGORY_BUDGET_EXCEEDED", "REGENERATION_OR_REFRESH_REQUIRED"],
            )

    did = uuid4()
    conn.execute(text("""
        INSERT INTO promotion.decision (
            decision_id, recommendation_id, decision, decided_by, decided_role,
            reason, shown_checksum, acknowledged_estimate, acknowledged_risks
        ) VALUES (
            :did, :rid, :dec, :by, :role, :reason, :chk, :ack_e, :ack_r
        )
    """), {
        "did": did, "rid": recommendation_id, "dec": decision, "by": decided_by,
        "role": decided_role, "reason": trimmed_reason, "chk": shown_checksum,
        "ack_e": acknowledged_estimate, "ack_r": acknowledged_risks,
    })
    conn.execute(
        text("UPDATE promotion.recommendation SET status = :st WHERE recommendation_id = :id"),
        {"st": decision, "id": recommendation_id},
    )
    if decision == "REJECTED":
        conn.execute(
            text("UPDATE promotion.budget_reservation SET status = 'RELEASED', updated_at = now() WHERE recommendation_id = :id"),
            {"id": recommendation_id},
        )

    audit_mod.append(
        conn,
        decided_by,
        f"promotion.recommendation.{decision.lower()}",
        f"promotion_recommendation:{recommendation_id}",
        {
            "decision_id": str(did),
            "role": decided_role,
            "reason": trimmed_reason,
            "shown_checksum": shown_checksum,
            "execution_status": "DISABLED_NO_PROMOTION_EXECUTED",
        },
    )

    if emit_outbox:
        now = datetime.now(UTC)
        env = EventEnvelope(
            event_id=uuid4(),
            event_type="promotion.recommendation.decided.v1",
            producer=PRODUCER_ID,
            aggregate_type="promotion_recommendation",
            aggregate_id=str(recommendation_id),
            aggregate_version=2,
            occurred_at=now,
            available_at=now,
            correlation_id=row["run_id"],
            idempotency_key=f"promo:decided:{recommendation_id}:{did}",
            world_version=row["world_version"],
            scenario_id=row["scenario_id"],
            scope_key=f"{row['sku']}:{row['store_scope']}",
            evidence_fingerprint=row["evidence_fingerprint"],
            payload=PromotionRecommendationDecidedPayload(
                recommendation_id=recommendation_id,
                decision_id=did,
                sku=row["sku"],
                store_scope=row["store_scope"],
                decision=decision,
                decided_by=decided_by,
                decided_role=decided_role,
                reason=trimmed_reason,
                shown_checksum=shown_checksum,
            ),
        )
        publish_event(conn, env)

    return {
        "decision_id": str(did),
        "recommendation_id": str(recommendation_id),
        "decision": decision,
        "status": decision,
        "execution_status": "DISABLED_NO_PROMOTION_EXECUTED",
    }


def expire_stale_reservations(conn: Connection) -> int:
    """Deadlock-free ordered bulk expiration skipping actively locked approvals (OBS-03).

    Locks both `budget_reservation` (b) and `recommendation` (r) so PostgreSQL READ COMMITTED
    EvalPlanQual re-evaluates `r.status = 'PENDING'` atomically and never expires an approved
    promotion's committed budget reservation.
    """
    res = conn.execute(text("""
        WITH due AS (
            SELECT b.reservation_id
            FROM promotion.budget_reservation b
            JOIN promotion.recommendation r ON r.recommendation_id = b.recommendation_id
            WHERE b.status = 'RESERVED' AND b.expires_at <= now() AND r.status = 'PENDING'
            ORDER BY r.sku, b.recommendation_id
            FOR UPDATE OF r, b SKIP LOCKED
        )
        UPDATE promotion.budget_reservation b
        SET status = 'EXPIRED', updated_at = now()
        FROM due
        WHERE b.reservation_id = due.reservation_id
    """))
    return int(res.rowcount or 0)


def mark_reservation_expired_if_due(engine, recommendation_id: UUID) -> bool:
    """Persist EXPIRED transition in its own committed transaction without clobbering APPROVED recs."""
    with engine.begin() as conn:
        row = conn.execute(text("""
            SELECT b.reservation_id
            FROM promotion.budget_reservation b
            JOIN promotion.recommendation r ON r.recommendation_id = b.recommendation_id
            WHERE b.recommendation_id = :id AND b.status = 'RESERVED'
              AND b.expires_at <= now() AND r.status = 'PENDING'
            FOR UPDATE OF r, b
        """), {"id": recommendation_id}).first()
        if row is None:
            return False
        res = conn.execute(text("""
            UPDATE promotion.budget_reservation
            SET status = 'EXPIRED', updated_at = now()
            WHERE reservation_id = :rid AND status = 'RESERVED'
        """), {"rid": row[0]})
        return bool(res.rowcount and res.rowcount > 0)
