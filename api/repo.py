"""All database access for the API. Plain SQL so every query is visible.

The important function is `decide()`: the approval row, the status change and the
audit row are written in ONE transaction. Either all three happen or none do.
"""
import hashlib
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Connection, Engine, text

from infra import audit, clock

REC_COLUMNS = """r.id, r.cycle_id, r.agent, r.action_type, r.scope_key, r.scope, r.proposal, r.evidence,
                 r.constraints_checked, r.confidence, r.narrative, r.narrative_source, r.model_versions,
                 r.data_snapshot_id, r.as_of_date, r.schema_version, r.status, r.created_at, r.expires_at"""


class NotFound(Exception):
    pass


class Conflict(Exception):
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
    """sha256 of what the reviewer sees: the recommendation content and its impacts.
    Status and decision are excluded (they change when the decision is made)."""
    shown = {k: v for k, v in detail.items()
             if k not in {"status", "decision", "shown_checksum", "is_expired", "business_now"}}
    return hashlib.sha256(audit.canonical(shown).encode("utf-8")).hexdigest()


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
               (r.proposal->>'persistent_days')::int AS persistent_days,
               COALESCE((r.proposal->>'depends_on_unvalidated_assumption')::boolean, false)
                   AS depends_on_unvalidated_assumption,
               i.p10 AS margin_p10, i.p50 AS margin_p50, i.p90 AS margin_p90, i.kind AS margin_kind
        FROM recs.recommendation r
        LEFT JOIN recs.impact i ON i.recommendation_id = r.id AND i.metric = 'gross_margin'
                               AND i.option_name = r.proposal->>'recommended_option'
        {"WHERE r.status = :status" if status else ""}
        ORDER BY (r.status = 'PENDING') DESC, r.confidence DESC, r.created_at DESC"""
    with engine.connect() as conn:
        now = clock.business_now(conn)
        rows = conn.execute(text(sql), {"status": status} if status else {}).mappings()
        out = []
        for r in rows:
            d = _jsonable(dict(r))
            d["is_expired"] = clock.is_expired(r["status"], r["expires_at"], now)
            out.append(d)
        return out


def _detail(conn: Connection, rec_id: UUID, *, lock: bool = False) -> dict[str, Any]:
    row = conn.execute(text(f"SELECT {REC_COLUMNS} FROM recs.recommendation r WHERE r.id = :id"
                            + (" FOR UPDATE" if lock else "")), {"id": rec_id}).mappings().first()
    if row is None:
        raise NotFound(str(rec_id))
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
    detail["shown_checksum"] = checksum(detail)
    return detail


def get_recommendation(engine: Engine, rec_id: UUID) -> dict[str, Any]:
    with engine.connect() as conn:
        return _detail(conn, rec_id)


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
def decide(engine: Engine, rec_id: UUID, outcome: str, actor: str, reason: str,
           shown_checksum: str | None) -> dict[str, Any]:
    """APPROVED or REJECTED. One transaction: lock rec -> check expiry/checksum -> write -> audit row.

    If a PENDING item is at or past expiry, EXPIRED status and RECOMMENDATION_EXPIRED audit row
    are committed first, and Conflict (HTTP 409) is raised only after the transaction exits.
    """
    expired_msg: str | None = None
    audit_hash = ""
    with engine.begin() as conn:
        detail = _detail(conn, rec_id, lock=True)        # FOR UPDATE: two clicks can't both win
        if detail["status"] != "PENDING":
            raise Conflict(f"recommendation is already {detail['status']}")
        now = clock.business_now(conn)
        expires_at = datetime.fromisoformat(detail["expires_at"]).astimezone(UTC)
        if now is not None and expires_at <= now:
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
            if shown_checksum and shown_checksum != detail["shown_checksum"]:
                raise Conflict("recommendation changed since you viewed it; reload and review again")
            conn.execute(text("""
                INSERT INTO decisions.approval (id, recommendation_id, actor, outcome, reason, shown_checksum)
                VALUES (:id, :rid, :actor, :outcome, :reason, :checksum)"""),
                {"id": uuid4(), "rid": rec_id, "actor": actor, "outcome": outcome, "reason": reason,
                 "checksum": detail["shown_checksum"]})
            conn.execute(text("UPDATE recs.recommendation SET status = :s WHERE id = :id"),
                         {"s": outcome, "id": rec_id})
            audit_hash = audit.append(conn, actor=actor, action=f"RECOMMENDATION_{outcome}",
                                      subject=f"recommendation:{rec_id}",
                                      payload={"reason": reason, "shown_checksum": detail["shown_checksum"],
                                               "scope_key": detail["scope_key"],
                                               "recommended_option": detail["proposal"]["recommended_option"],
                                               "new_price": detail["proposal"]["new_price"]})
    if expired_msg is not None:
        raise Conflict(expired_msg)
    return {"id": str(rec_id), "status": outcome, "audit_hash": audit_hash}
