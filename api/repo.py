"""All database access for the API. Plain SQL so every query is visible.

Phase 1E guarantees in `decide()`:
- Single transaction with consistent lock ordering (per-SKU advisory lock -> rec row FOR UPDATE).
- Single business timestamp read inside the transaction; missing clock -> 503 (never wall time).
- Exact expiry precedence: expired PENDING item commits EXPIRED + single audit row -> 409
  even when shown_checksum is omitted.
- Fresh PENDING item requires valid shown_checksum (missing -> 422, mismatch -> 409).
- Approvals revalidate open revision conflicts, hard constraints (exact Decimal), policy snapshot,
  source price freshness, overlapping same-SKU national price approvals, and risk acknowledgement.
- Authorized rejection remains available for blocked/stale pending items.
- Actor ALWAYS comes from the server-side principal, never from the client body.
"""
import hashlib
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Connection, Engine, text

from engines import competitive as eng
from infra import audit, clock
from policy import load_policy_snapshot

REC_COLUMNS = """r.id, r.cycle_id, r.agent, r.action_type, r.scope_key, r.scope, r.proposal, r.evidence,
                 r.constraints_checked, r.confidence, r.narrative, r.narrative_source, r.model_versions,
                 r.data_snapshot_id, r.as_of_date, r.schema_version, r.status, r.created_at, r.expires_at,
                 r.policy_sha256, r.data_fingerprint, r.content_checksum"""

_DISPLAY_ONLY_KEYS = frozenset({
    "status",
    "decision",
    "shown_checksum",
    "is_expired",
    "business_now",
    "approvable",
    "blocked_reason",
    "revision_conflict",
    "stale_reasons",
    "legacy_unchecked",
    "requires_risk_ack",
    "policy_current_sha256",
    "execution_status",
})


class NotFound(Exception):
    pass


class Conflict(Exception):
    pass


class ChecksumRequired(Exception):
    pass


class RiskAckRequired(Exception):
    pass


class ClockUnavailable(Exception):
    pass


def _jsonable(row: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for k, v in row.items():
        if isinstance(v, UUID):
            v = str(v)
        elif hasattr(v, "isoformat"):
            v = v.isoformat()
        elif isinstance(v, Decimal):
            v = str(v)
        out[k] = v
    return out


def checksum(detail: dict[str, Any]) -> str:
    """sha256 of immutable recommendation content and its impacts.
    Mutable/display fields are excluded so display refreshes never trigger false mismatches."""
    shown = {k: v for k, v in detail.items() if k not in _DISPLAY_ONLY_KEYS}
    return hashlib.sha256(audit.canonical(shown).encode("utf-8")).hexdigest()


def _lock_sku(conn: Connection, sku: str) -> None:
    conn.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                 {"k": f"national_price_sku:{sku}"})


def _open_revision_conflict(conn: Connection, rec_id: UUID) -> dict[str, Any] | None:
    row = conn.execute(text("""
        SELECT id, existing_recommendation_id, existing_status, conflict_reason,
               existing_fingerprint, incoming_fingerprint, detected_at, status
        FROM recs.revision_conflict
        WHERE existing_recommendation_id = :id AND status = 'OPEN'
        ORDER BY detected_at DESC
        LIMIT 1"""), {"id": rec_id}).mappings().first()
    return _jsonable(dict(row)) if row else None


def evaluate_approvability(
    conn: Connection,
    detail: dict[str, Any],
    now: datetime | None,
    *,
    include_overlap: bool = False,
) -> dict[str, Any]:
    """Server-side guard checking constraints, consistency, revision conflicts, freshness,
    policy snapshot, and overlapping national price approvals."""
    proposal = detail.get("proposal") or {}
    scope = detail.get("scope") or {}
    sku = scope.get("sku")
    rec_id = UUID(str(detail["id"]))
    rec_opt = proposal.get("recommended_option")
    options = proposal.get("options") or []
    checks = detail.get("constraints_checked") or []
    stale_reasons: list[str] = []
    blocked_reasons: list[str] = []
    legacy_unchecked = False

    # 1. Open revision conflict
    conflict = _open_revision_conflict(conn, rec_id)
    if conflict is not None:
        stale_reasons.append(f"revision conflict open: {conflict['conflict_reason']}")

    # 2. Explicit infeasible/blocked marker
    if proposal.get("has_feasible_option") is False or proposal.get("blocked") is True:
        blocked_reasons.append(
            proposal.get("blocked_reason") or "no permitted options pass hard policy constraints"
        )

    # 3. Consistency between recommended_option, options, and new_price
    selected_opt_obj = None
    if options:
        matches = [o for o in options if o.get("name") == rec_opt]
        if not matches:
            blocked_reasons.append(f"inconsistent proposal: recommended_option {rec_opt!r} not in options")
        else:
            selected_opt_obj = matches[0]
            if selected_opt_obj.get("passes_guardrails") is False:
                blocked_reasons.append(f"selected option {rec_opt!r} failed guardrails")
            if (
                proposal.get("new_price") is not None
                and selected_opt_obj.get("new_price") is not None
                and Decimal(str(selected_opt_obj["new_price"])) != Decimal(str(proposal["new_price"]))
            ):
                blocked_reasons.append(
                    f"inconsistent proposal: new_price {proposal['new_price']} != option price {selected_opt_obj['new_price']}"
                )

    # 4. Failing / absent / incomplete constraints_checked for the SELECTED option only
    # (A failed non-selected alternative MUST NOT reject a safe winner.)
    selected_checks = [c for c in checks if str(c.get("rule_id", "")).startswith(f"{rec_opt}:")]
    failed_selected = [c for c in selected_checks if c.get("passed") is not True]
    if failed_selected:
        blocked_reasons.append(
            "selected option failed hard constraint(s): "
            + "; ".join(f"{c.get('rule_id')} ({c.get('detail')})" for c in failed_selected)
        )

    requires_strict_checks = bool(
        options
        or proposal.get("unit_cost") is not None
        or proposal.get("proposal_schema_version") is not None
    )
    if requires_strict_checks:
        present_rules = {str(c.get("rule_id", "")).split(":", 1)[1] for c in selected_checks if ":" in str(c.get("rule_id", ""))}
        missing_rules = sorted(eng.REQUIRED_RULES - present_rules)
        if missing_rules:
            blocked_reasons.append(
                f"incomplete constraint checks for {rec_opt!r}: missing {missing_rules}"
            )
    elif not checks:
        legacy_unchecked = True

    # 5. Policy snapshot freshness (re-check against live policy file)
    current_snap = load_policy_snapshot("competitive")
    rec_policy_sha = detail.get("policy_sha256") or proposal.get("policy_sha256")
    if rec_policy_sha and rec_policy_sha != current_snap.sha256:
        stale_reasons.append(
            f"policy changed since recommendation was generated (rec={rec_policy_sha[:12]}, current={current_snap.sha256[:12]})"
        )

    # 6. Source price freshness & live exact hard limits
    if sku and now is not None:
        live_price_row = conn.execute(text("""
            SELECT price, price_date FROM facts.our_price
            WHERE sku = :sku AND price_date <= :d
            ORDER BY price_date DESC LIMIT 1"""), {"sku": sku, "d": now.date()}).mappings().first()
        if live_price_row is not None and proposal.get("current_price") is not None:
            if Decimal(str(live_price_row["price"])) != Decimal(str(proposal["current_price"])):
                stale_reasons.append(
                    f"current shelf price changed since proposal (proposal={proposal['current_price']}, live={live_price_row['price']})"
                )

        if proposal.get("new_price") is not None and proposal.get("current_price") is not None:
            live_cost = conn.execute(
                text("SELECT cost FROM core.product WHERE sku = :sku"), {"sku": sku}
            ).scalar()
            if (live_cost is not None and proposal.get("unit_cost") is not None
                    and Decimal(str(live_cost)) != Decimal(str(proposal["unit_cost"]))):
                stale_reasons.append(
                    f"unit cost changed since proposal (proposal={proposal['unit_cost']}, live={live_cost})"
                )
            src_cost = live_cost if live_cost is not None else proposal.get("unit_cost")
            if src_cost is not None:
                live_checks = eng.check_exact_price_constraints(
                    current_price=Decimal(str(live_price_row["price"])) if live_price_row else Decimal(str(proposal["current_price"])),
                    proposed_price=Decimal(str(proposal["new_price"])),
                    cost=Decimal(str(src_cost)),
                    margin_floor_pct=Decimal(str(current_snap.data["margin_floor_pct"])),
                    max_price_step_pct=Decimal(str(current_snap.data["max_price_step_pct"])),
                )
                for r in live_checks:
                    if not r.passed:
                        blocked_reasons.append(f"live policy check failed: {r.rule_id} ({r.detail})")

    # 7. Overlapping national price change approval on same SKU (different competitors included)
    if include_overlap and sku and now is not None and rec_opt != "HOLD":
        overlap = conn.execute(text("""
            SELECT id, scope_key, proposal->>'new_price' AS new_price, expires_at
            FROM recs.recommendation
            WHERE scope->>'sku' = :sku
              AND id != :id
              AND status = 'APPROVED'
              AND proposal->>'recommended_option' != 'HOLD'
              AND expires_at > :now
            ORDER BY created_at DESC
            LIMIT 1"""), {"sku": sku, "id": rec_id, "now": now}).mappings().first()
        if overlap is not None:
            stale_reasons.append(
                f"overlapping national price change already approved for {sku} ({overlap['scope_key']} at {overlap['new_price']})"
            )

    all_reasons = blocked_reasons + stale_reasons
    return {
        "approvable": not all_reasons,
        "blocked_reason": "; ".join(all_reasons) if all_reasons else None,
        "revision_conflict": conflict,
        "stale_reasons": stale_reasons,
        "legacy_unchecked": legacy_unchecked,
        "requires_risk_ack": bool(proposal.get("depends_on_unvalidated_assumption")),
        "policy_current_sha256": current_snap.sha256,
    }


# ------------------------------------------------------------------ reads
def health(engine: Engine) -> dict[str, Any]:
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))
        latest = conn.execute(text("SELECT max(price_date) FROM facts.competitor_price")).scalar()
        pending = conn.execute(text("SELECT count(*) FROM recs.recommendation WHERE status='PENDING'")).scalar()
    return {"status": "ok", "database": "ok", "latest_data_date": latest and latest.isoformat(),
            "pending_recommendations": pending}


def products(engine: Engine) -> list[dict[str, Any]]:
    sql = text("""
        SELECT p.sku, p.name, p.category, p.brand_tier, p.pack_size, p.unit, p.cost, p.is_kvi,
               op.price AS current_price, op.price_date, p.source
        FROM core.product p
        LEFT JOIN LATERAL (SELECT price, price_date FROM facts.our_price o
                           WHERE o.sku = p.sku ORDER BY price_date DESC LIMIT 1) op ON true
        ORDER BY p.category, p.sku""")
    with engine.connect() as conn:
        return [_jsonable(dict(r)) for r in conn.execute(sql).mappings()]


def list_recommendations(engine: Engine, status: str | None) -> list[dict[str, Any]]:
    sql = f"""
        SELECT r.id, r.agent, r.action_type, r.scope_key, r.scope, r.status, r.confidence,
               r.narrative_source, r.as_of_date, r.created_at, r.expires_at,
               r.proposal->>'recommended_option' AS recommended_option,
               r.proposal->>'current_price' AS current_price,
               r.proposal->>'new_price' AS new_price,
               r.proposal->>'competitor_price' AS competitor_price,
               r.proposal->>'gap_pct' AS gap_pct,
               r.proposal->>'gap_direction' AS gap_direction,
               (r.proposal->>'persistent_days')::int AS persistent_days,
               COALESCE((r.proposal->>'depends_on_unvalidated_assumption')::boolean, false)
                   AS depends_on_unvalidated_assumption,
               COALESCE((r.proposal->>'has_feasible_option')::boolean, true)
                   AS has_feasible_option,
               EXISTS (SELECT 1 FROM recs.revision_conflict rc
                       WHERE rc.existing_recommendation_id = r.id AND rc.status = 'OPEN')
                   AS has_revision_conflict,
               i.p10 AS margin_p10, i.p50 AS margin_p50, i.p90 AS margin_p90, i.kind AS margin_kind
        FROM recs.recommendation r
        LEFT JOIN recs.impact i ON i.recommendation_id = r.id AND i.metric = 'gross_margin'
                               AND i.option_name = r.proposal->>'recommended_option'
        {"WHERE r.status = :status" if status else ""}
        ORDER BY (r.status = 'PENDING') DESC, r.confidence DESC, r.scope_key ASC, r.created_at DESC"""
    with engine.connect() as conn:
        now = clock.business_now(conn)
        rows = conn.execute(text(sql), {"status": status} if status else {}).mappings()
        out = []
        for r in rows:
            d = _jsonable(dict(r))
            d["is_expired"] = clock.is_expired(r["status"], r["expires_at"], now)
            out.append(d)
        return out


def _detail(conn: Connection, rec_id: UUID, *, lock: bool = False,
            now: datetime | None = None, evaluate: bool = True) -> dict[str, Any]:
    row = conn.execute(text(f"SELECT {REC_COLUMNS} FROM recs.recommendation r WHERE r.id = :id"
                            + (" FOR UPDATE" if lock else "")), {"id": rec_id}).mappings().first()
    if row is None:
        raise NotFound(str(rec_id))
    if now is None:
        now = clock.business_now(conn)
    detail = _jsonable(dict(row))
    detail["impacts"] = [_jsonable(dict(i)) for i in conn.execute(text("""
        SELECT option_name, metric, kind, p10, p50, p90, unit, method, model_version, as_of
        FROM recs.impact WHERE recommendation_id = :id
        ORDER BY option_name, metric"""), {"id": rec_id}).mappings()]
    dec = conn.execute(text("""SELECT actor, outcome, reason, decided_at FROM decisions.approval
                               WHERE recommendation_id = :id"""), {"id": rec_id}).mappings().first()
    detail["decision"] = _jsonable(dict(dec)) if dec else None
    detail["is_expired"] = clock.is_expired(row["status"], row["expires_at"], now)
    detail["business_now"] = now.isoformat() if now is not None else None
    detail["execution_status"] = "DISABLED_NO_STORE_PRICE_CHANGED"
    detail["shown_checksum"] = checksum(detail)
    if evaluate:
        meta = evaluate_approvability(conn, detail, now, include_overlap=False)
        detail.update(meta)
    return detail


def get_recommendation(engine: Engine, rec_id: UUID) -> dict[str, Any]:
    with engine.connect() as conn:
        return _detail(conn, rec_id)


def list_conflicts(engine: Engine, status: str | None = None) -> list[dict[str, Any]]:
    sql = f"""
        SELECT id, existing_recommendation_id, cycle_id, agent, action_type, scope_key, sku,
               as_of_date, existing_fingerprint, incoming_fingerprint, existing_status,
               conflict_reason, incoming_payload, status, detected_at
        FROM recs.revision_conflict
        {"WHERE status = :status" if status else ""}
        ORDER BY detected_at DESC"""
    with engine.connect() as conn:
        return [_jsonable(dict(r)) for r in conn.execute(text(sql), {"status": status} if status else {}).mappings()]


def audit_log(engine: Engine, limit: int, subject: str | None) -> dict[str, Any]:
    with engine.connect() as conn:
        rows = conn.execute(text(f"""
            SELECT seq, ts, actor, action, subject, payload, prev_hash, hash FROM audit.log
            {"WHERE subject = :subject" if subject else ""}
            ORDER BY seq DESC LIMIT :limit"""), {"limit": limit, "subject": subject}).mappings()
        items = [_jsonable(dict(r)) for r in rows]
        chain = audit.verify_chain(conn)
    return {"chain": chain, "items": items}


# ------------------------------------------------------------------ write
def decide(
    engine: Engine,
    rec_id: UUID,
    outcome: str,
    actor: str,
    reason: str,
    shown_checksum: str | None,
    *,
    acknowledge_unvalidated_assumptions: bool = False,
    authorize_category: Callable[[str | None], None] | None = None,
) -> dict[str, Any]:
    """APPROVED or REJECTED in ONE transaction with strict precedence:
    1. Lock SKU advisory lock -> lock recommendation row FOR UPDATE.
    2. Already decided/expired -> 409.
    3. Read single business timestamp; missing clock -> 503 (never wall time).
    4. Expired PENDING -> commit EXPIRED + single audit row, then 409 (even if checksum omitted).
    5. Missing shown_checksum on fresh PENDING -> 422.
    6. Mismatched shown_checksum -> 409.
    7. Authorize principal against category scope -> 403.
    8. For APPROVED: revalidate conflicts, exact constraints, freshness, policy, overlaps -> 409;
       require risk acknowledgement for assumption-dependent items -> 422.
    9. Write decision, status update, and hash-chained audit row atomically.
    """
    expired_msg: str | None = None
    audit_hash = ""
    with engine.begin() as conn:
        # Look up SKU first to lock in consistent order (matches store.save)
        sku = conn.execute(
            text("SELECT scope->>'sku' FROM recs.recommendation WHERE id = :id"),
            {"id": rec_id},
        ).scalar()
        if sku is None:
            exists = conn.execute(
                text("SELECT 1 FROM recs.recommendation WHERE id = :id"), {"id": rec_id}
            ).scalar()
            if exists is None:
                raise NotFound(str(rec_id))
        else:
            _lock_sku(conn, str(sku))

        # Single business clock read inside the locked transaction
        now = clock.business_now(conn)
        detail = _detail(conn, rec_id, lock=True, now=now, evaluate=False)
        if detail["status"] != "PENDING":
            raise Conflict(f"recommendation is already {detail['status']}")
        if now is None:
            raise ClockUnavailable("business clock unavailable; no price data exists for decisions")

        expires_at = datetime.fromisoformat(detail["expires_at"]).astimezone(UTC)
        if expires_at <= now:
            conn.execute(text("UPDATE recs.recommendation SET status = 'EXPIRED' WHERE id = :id"),
                         {"id": rec_id})
            audit.append(conn, actor=actor, action="RECOMMENDATION_EXPIRED",
                         subject=f"recommendation:{rec_id}",
                         payload={"scope_key": detail["scope_key"],
                                  "expires_at": expires_at.isoformat(),
                                  "business_now": now.isoformat(),
                                  "trigger": f"decision_attempt:{outcome}"})
            expired_msg = f"recommendation expired at {expires_at.isoformat()}"
        else:
            if authorize_category is not None:
                authorize_category((detail.get("scope") or {}).get("category"))
            if not shown_checksum:
                raise ChecksumRequired(
                    "shown_checksum is required to approve or reject a current pending recommendation"
                )
            if shown_checksum != detail["shown_checksum"]:
                raise Conflict("recommendation changed since you viewed it; reload and review again")
            if outcome == "APPROVED":
                meta = evaluate_approvability(conn, detail, now, include_overlap=True)
                if not meta["approvable"]:
                    raise Conflict(f"approval blocked: {meta['blocked_reason']}")
                if meta["requires_risk_ack"] and not acknowledge_unvalidated_assumptions:
                    raise RiskAckRequired(
                        "explicit acknowledgement is required before approving a recommendation "
                        "that depends on unvalidated assumptions"
                    )
            conn.execute(text("""
                INSERT INTO decisions.approval (id, recommendation_id, actor, outcome, reason, shown_checksum)
                VALUES (:id, :rid, :actor, :outcome, :reason, :checksum)"""),
                {"id": uuid4(), "rid": rec_id, "actor": actor, "outcome": outcome, "reason": reason,
                 "checksum": detail["shown_checksum"]})
            conn.execute(text("UPDATE recs.recommendation SET status = :s WHERE id = :id"),
                         {"s": outcome, "id": rec_id})
            audit_hash = audit.append(
                conn, actor=actor, action=f"RECOMMENDATION_{outcome}",
                subject=f"recommendation:{rec_id}",
                payload={
                    "reason": reason,
                    "shown_checksum": detail["shown_checksum"],
                    "scope_key": detail["scope_key"],
                    "recommended_option": detail["proposal"]["recommended_option"],
                    "new_price": detail["proposal"]["new_price"],
                    "business_now": now.isoformat(),
                    "policy_sha256": detail.get("policy_sha256"),
                    "data_fingerprint": detail.get("data_fingerprint"),
                    "acknowledge_unvalidated_assumptions": acknowledge_unvalidated_assumptions,
                    "execution_status": "DISABLED_NO_STORE_PRICE_CHANGED",
                },
            )
    if expired_msg is not None:
        raise Conflict(expired_msg)
    return {
        "id": str(rec_id),
        "status": outcome,
        "actor": actor,
        "audit_hash": audit_hash,
        "execution_status": "DISABLED_NO_STORE_PRICE_CHANGED",
        "message": "Decision recorded. No store price changed.",
    }
