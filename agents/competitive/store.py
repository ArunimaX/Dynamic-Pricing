"""emit: persist recommendations atomically (one transaction for everything).

Phase 1E-A1 guarantees:
- Per-SKU advisory locks serialize overlapping national price proposals across competitors.
- Exact same-day replay compares SKU-scoped `recommendation_evidence_fingerprint` (NOT
  `cycle_data_fingerprint`), so changing one SKU never conflicts unrelated SKUs.
- Changed same-day evidence records a durable `recs.revision_conflict` and invalidates
  stale `PENDING` rows without mutating approved/rejected historical rows.
- Rerunning when prior `PENDING` recs no longer qualify (or competitor winner changed,
  or input quarantined, or newer market date arrived) records durable invalidation and
  an audit entry even when no replacement candidate is emitted.
"""
from decimal import Decimal
import hashlib
import json
from datetime import UTC, date, datetime, time
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from sqlalchemy import Engine, text

from contracts import Recommendation
from contracts.events import CompetitiveRecommendationCreatedPayload, EventEnvelope
from infra import audit
from infra.events import publish_event

INSERT_REC = text("""
INSERT INTO recs.recommendation
  (id, cycle_id, agent, action_type, scope_key, scope, proposal, evidence, constraints_checked,
   confidence, narrative, narrative_source, model_versions, data_snapshot_id, as_of_date,
   schema_version, expires_at, policy_sha256, data_fingerprint, cycle_data_fingerprint,
   recommendation_evidence_fingerprint, content_checksum)
VALUES
  (:id, :cycle_id, :agent, :action_type, :scope_key, CAST(:scope AS jsonb), CAST(:proposal AS jsonb),
   CAST(:evidence AS jsonb), CAST(:constraints AS jsonb), :confidence, :narrative, :narrative_source,
   CAST(:model_versions AS jsonb), :data_snapshot_id, :as_of_date, :schema_version, :expires_at,
   :policy_sha256, :data_fingerprint, :cycle_data_fingerprint, :rec_ev_fp, :content_checksum)
ON CONFLICT (agent, action_type, scope_key, as_of_date) DO NOTHING
RETURNING id""")

INSERT_IMPACT = text("""
INSERT INTO recs.impact (id, recommendation_id, option_name, metric, kind, p10, p50, p90, unit,
                         method, model_version, as_of)
VALUES (:id, :rid, :option_name, :metric, :kind, :p10, :p50, :p90, :unit, :method, :model_version, :as_of)""")

INSERT_LLM_LOG = text("""
INSERT INTO llm.call_log (id, agent, prompt_id, prompt_hash, model, input_tokens, output_tokens,
                          latency_ms, status, output, error)
VALUES (:id, :agent, :prompt_id, :prompt_hash, :model, :input_tokens, :output_tokens,
        :latency_ms, :status, :output, :error)""")

INSERT_CONFLICT = text("""
INSERT INTO recs.revision_conflict
  (id, existing_recommendation_id, cycle_id, agent, action_type, scope_key, sku, as_of_date,
   existing_fingerprint, incoming_fingerprint, existing_status, conflict_reason, incoming_payload)
VALUES
  (:id, :existing_id, :cycle_id, :agent, :action_type, :scope_key, :sku, :as_of_date,
   :existing_fp, :incoming_fp, :existing_status, :reason, CAST(:payload AS jsonb))
ON CONFLICT (existing_recommendation_id, incoming_fingerprint) DO NOTHING
RETURNING id""")


def _semantic_checksum(
    *,
    proposal: dict[str, Any],
    constraints_checked: list[dict[str, Any]],
    impacts: list[dict[str, Any]],
    as_of_date: str,
    policy_sha256: str | None,
    rec_ev_fp: str | None,
) -> str:
    # Exclude cycle-wide provenance and narrative wording from SKU semantic replay identity.
    scoped_proposal = {
        k: v for k, v in proposal.items()
        if k not in {"cycle_data_fingerprint", "template_narrative"}
    }
    sorted_impacts = sorted(
        impacts, key=lambda i: (str(i.get("option_name", "")), str(i.get("metric", "")))
    )
    payload = {
        "as_of_date": as_of_date,
        "policy_sha256": policy_sha256,
        "recommendation_evidence_fingerprint": rec_ev_fp,
        "proposal": scoped_proposal,
        "constraints_checked": sorted(constraints_checked, key=lambda c: str(c.get("rule_id", ""))),
        "impacts": [
            {
                "option_name": i.get("option_name"),
                "metric": i.get("metric"),
                "kind": str(i.get("kind")),
                "p10": str(i.get("p10")) if i.get("p10") is not None else None,
                "p50": str(i.get("p50")),
                "p90": str(i.get("p90")) if i.get("p90") is not None else None,
                "unit": i.get("unit"),
            }
            for i in sorted_impacts
        ],
    }
    return hashlib.sha256(audit.canonical(payload).encode("utf-8")).hexdigest()


def lock_sku(conn, sku: str) -> None:
    """Serialize overlapping national price proposals/decisions for the same SKU."""
    conn.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                 {"k": f"national_price_sku:{sku}"})


def save(
    engine: Engine,
    recs: list[Recommendation],
    llm_logs: list[dict[str, Any]],
    *,
    actor: str,
    blocked: list[dict[str, Any]] | None = None,
    quarantined: list[dict[str, Any]] | None = None,
    quarantine_counts: dict[str, int] | None = None,
    cycle_id: UUID | None = None,
    as_of: date | None = None,
    reconcile_stale: bool = False,
) -> dict[str, Any]:
    emitted: list[str] = []
    skipped = 0
    conflicts: list[dict[str, Any]] = []
    invalidated: list[dict[str, Any]] = []
    blocked_logged = 0

    ordered_recs = sorted(recs, key=lambda r: (str(r.scope.get("sku", "")), r.scope_key))
    active_scope_keys_by_sku: dict[str, set[str]] = {}
    for r in ordered_recs:
        active_scope_keys_by_sku.setdefault(str(r.scope.get("sku", "")), set()).add(r.scope_key)
    blocked_scope_keys = {str(b["scope_key"]) for b in (blocked or [])}
    quarantined_skus = {str(q["sku"]) for q in (quarantined or []) if q.get("sku")}

    agent_name = actor.split(":", 1)[1] if ":" in actor else actor

    with engine.begin() as conn:
        # Gather existing PENDING SKUs when reconciling stale evidence so locks stay sorted
        pending_rows = []
        lock_skus = {str(r.scope.get("sku", "")) for r in ordered_recs if r.scope.get("sku")}
        if reconcile_stale and as_of is not None:
            cand_skus = conn.execute(text("""
                SELECT DISTINCT scope->>'sku' FROM recs.recommendation
                WHERE agent = :agent AND status = 'PENDING' AND as_of_date <= :as_of"""),
                {"agent": agent_name, "as_of": as_of}).scalars().all()
            lock_skus.update(str(s) for s in cand_skus if s)

        for sku in sorted(lock_skus):
            lock_sku(conn, sku)

        for log in llm_logs:
            conn.execute(INSERT_LLM_LOG, {"id": uuid4(), **log})

        for r in ordered_recs:
            d = r.model_dump(mode="json")
            policy_sha = r.proposal.get("policy_sha256")
            cycle_fp = r.proposal.get("cycle_data_fingerprint")
            rec_ev_fp = r.proposal.get("recommendation_evidence_fingerprint") or r.proposal.get("data_fingerprint")
            c_checksum = _semantic_checksum(
                proposal=d["proposal"],
                constraints_checked=d["constraints_checked"],
                impacts=d["expected_impact"],
                as_of_date=r.as_of_date.isoformat(),
                policy_sha256=policy_sha,
                rec_ev_fp=rec_ev_fp,
            )
            rid = conn.execute(INSERT_REC, {
                "id": r.id, "cycle_id": r.cycle_id, "agent": r.agent, "action_type": r.action_type.value,
                "scope_key": r.scope_key, "scope": json.dumps(d["scope"]), "proposal": json.dumps(d["proposal"]),
                "evidence": json.dumps(d["evidence"]), "constraints": json.dumps(d["constraints_checked"]),
                "confidence": r.confidence, "narrative": r.narrative, "narrative_source": r.narrative_source.value,
                "model_versions": json.dumps(d["model_versions"]), "data_snapshot_id": r.data_snapshot_id,
                "as_of_date": r.as_of_date, "schema_version": r.schema_version, "expires_at": r.expires_at,
                "policy_sha256": policy_sha, "data_fingerprint": rec_ev_fp,
                "cycle_data_fingerprint": cycle_fp, "rec_ev_fp": rec_ev_fp, "content_checksum": c_checksum,
            }).scalar()
            if rid is None:
                existing = conn.execute(text("""
                    SELECT id, status, data_snapshot_id, policy_sha256, data_fingerprint,
                           recommendation_evidence_fingerprint, content_checksum, proposal, constraints_checked
                    FROM recs.recommendation
                    WHERE agent = :agent AND action_type = :action_type
                      AND scope_key = :scope_key AND as_of_date = :as_of_date
                    FOR UPDATE"""), {
                    "agent": r.agent,
                    "action_type": r.action_type.value,
                    "scope_key": r.scope_key,
                    "as_of_date": r.as_of_date,
                }).mappings().one()
                ex_ev_fp = existing["recommendation_evidence_fingerprint"] or existing["data_fingerprint"]
                existing_fp = existing["content_checksum"]
                if existing_fp is None:
                    ex_impacts = [dict(i) for i in conn.execute(text("""
                        SELECT option_name, metric, kind, p10, p50, p90, unit
                        FROM recs.impact WHERE recommendation_id = :id"""), {"id": existing["id"]}).mappings()]
                    existing_fp = _semantic_checksum(
                        proposal=existing["proposal"],
                        constraints_checked=existing["constraints_checked"],
                        impacts=ex_impacts,
                        as_of_date=r.as_of_date.isoformat(),
                        policy_sha256=existing["policy_sha256"],
                        rec_ev_fp=ex_ev_fp,
                    )
                if ex_ev_fp == rec_ev_fp and existing["policy_sha256"] == policy_sha and existing_fp == c_checksum:
                    skipped += 1
                    continue

                reason = "changed same-day scoped evidence or policy under existing recommendation key"
                if existing["policy_sha256"] != policy_sha:
                    reason = "STALE_POLICY: policy_sha256 changed for same-day recommendation"
                elif ex_ev_fp != rec_ev_fp:
                    reason = "STALE_EVIDENCE: recommendation_evidence_fingerprint changed for same-day recommendation"

                cid = conn.execute(INSERT_CONFLICT, {
                    "id": uuid4(),
                    "existing_id": existing["id"],
                    "cycle_id": r.cycle_id,
                    "agent": r.agent,
                    "action_type": r.action_type.value,
                    "scope_key": r.scope_key,
                    "sku": str(r.scope.get("sku", "")),
                    "as_of_date": r.as_of_date,
                    "existing_fp": existing_fp,
                    "incoming_fp": c_checksum,
                    "existing_status": existing["status"],
                    "reason": reason,
                    "payload": json.dumps({
                        "data_snapshot_id": r.data_snapshot_id,
                        "cycle_data_fingerprint": cycle_fp,
                        "recommendation_evidence_fingerprint": rec_ev_fp,
                        "policy_sha256": policy_sha,
                        "recommended_option": r.proposal["recommended_option"],
                        "new_price": r.proposal["new_price"],
                    }),
                }).scalar()
                # Mark PENDING recommendation as invalidated (never touch APPROVED/REJECTED history!)
                if existing["status"] == "PENDING":
                    conn.execute(text("""
                        UPDATE recs.recommendation
                        SET invalidated_at = COALESCE(invalidated_at, now()),
                            invalidation_reason = :reason
                        WHERE id = :id"""), {"id": existing["id"], "reason": reason})
                conflict_info = {
                    "existing_recommendation_id": str(existing["id"]),
                    "existing_status": existing["status"],
                    "scope_key": r.scope_key,
                    "reason": reason,
                    "incoming_fingerprint": c_checksum,
                    "existing_fingerprint": existing_fp,
                }
                if cid is not None:
                    audit.append(conn, actor=actor, action="REVISION_CONFLICT_DETECTED",
                                 subject=f"recommendation:{existing['id']}",
                                 payload={**conflict_info, "conflict_id": str(cid)})
                conflicts.append(conflict_info)
                continue

            for i in r.expected_impact:
                conn.execute(INSERT_IMPACT, {"id": uuid4(), "rid": r.id, **i.model_dump(mode="python"),
                                             "kind": i.kind.value})
            audit.append(conn, actor=actor, action="RECOMMENDATION_CREATED", subject=f"recommendation:{r.id}",
                         payload={"scope_key": r.scope_key, "action_type": r.action_type.value,
                                  "recommended_option": r.proposal["recommended_option"],
                                  "model_versions": r.model_versions, "data_snapshot_id": r.data_snapshot_id,
                                  "policy_sha256": policy_sha,
                                  "cycle_data_fingerprint": cycle_fp,
                                  "recommendation_evidence_fingerprint": rec_ev_fp})
            occ = datetime.combine(r.as_of_date, time.min, tzinfo=UTC)
            if policy_sha and rec_ev_fp and c_checksum:
                publish_event(conn, EventEnvelope(
                    event_id=uuid5(NAMESPACE_URL, f"uc4:competitive:rec:{r.id}"),
                    event_type="competitive.recommendation.created.v1",
                    producer=actor,
                    aggregate_type="recommendation",
                    aggregate_id=r.scope_key,
                    occurred_at=occ,
                    available_at=occ,
                    correlation_id=r.cycle_id,
                    idempotency_key=f"rec:{r.id}",
                    scenario_id="baseline",
                    scope_key=r.scope_key,
                    evidence_fingerprint=rec_ev_fp,
                    payload=CompetitiveRecommendationCreatedPayload(
                        recommendation_id=r.id,
                        cycle_id=r.cycle_id,
                        sku=str(r.scope.get("sku", "")),
                        competitor_id=str(r.scope.get("competitor_id", "")),
                        action=str(r.proposal["recommended_option"]),
                        current_price=Decimal(str(r.proposal["current_price"])),
                        proposed_price=Decimal(str(r.proposal["new_price"])),
                        currency="GBP",
                        policy_version=str(r.proposal.get("policy_version", "unknown")),
                        policy_sha256=policy_sha,
                        recommendation_evidence_fingerprint=rec_ev_fp,
                        content_checksum=c_checksum,
                    ),
                ))
            emitted.append(str(r.id))

        # Reconcile stale PENDING recommendations whose evidence no longer qualifies, winner changed,
        # input was quarantined, or a newer market date superseded them.
        if reconcile_stale and as_of is not None:
            pending_rows = conn.execute(text("""
                SELECT id, scope_key, scope->>'sku' AS sku, as_of_date, invalidated_at, invalidation_reason
                FROM recs.recommendation
                WHERE agent = :agent AND status = 'PENDING' AND as_of_date <= :as_of
                ORDER BY scope_key, id
                FOR UPDATE"""), {"agent": agent_name, "as_of": as_of}).mappings().all()
            for row in pending_rows:
                sku = str(row["sku"] or "")
                sk = str(row["scope_key"])
                reason_code: str | None = None
                if row["as_of_date"] < as_of:
                    reason_code = "SUPERSEDED_BY_NEWER_DATE"
                elif sk not in active_scope_keys_by_sku.get(sku, set()):
                    if sk in blocked_scope_keys:
                        reason_code = "BLOCKED_INFEASIBLE"
                    elif active_scope_keys_by_sku.get(sku):
                        reason_code = "COMPETITOR_WINNER_CHANGED"
                    elif sku in quarantined_skus:
                        reason_code = "EVIDENCE_QUARANTINED"
                    else:
                        reason_code = "EVIDENCE_NO_LONGER_QUALIFIES"
                if reason_code is None:
                    continue
                already_same = (row["invalidated_at"] is not None and row["invalidation_reason"] == reason_code)
                if not already_same:
                    conn.execute(text("""
                        UPDATE recs.recommendation
                        SET invalidated_at = COALESCE(invalidated_at, now()),
                            invalidation_reason = :reason
                        WHERE id = :id"""), {"id": row["id"], "reason": reason_code})
                    audit.append(
                        conn, actor=actor, action="RECOMMENDATION_INVALIDATED_STALE_EVIDENCE",
                        subject=f"recommendation:{row['id']}",
                        payload={"scope_key": sk, "sku": sku, "as_of_date": row["as_of_date"].isoformat(),
                                 "reconciled_as_of": as_of.isoformat(), "reason_code": reason_code,
                                 "cycle_id": str(cycle_id) if cycle_id else None},
                    )
                    invalidated.append({
                        "id": str(row["id"]), "scope_key": sk, "sku": sku, "reason_code": reason_code,
                    })

        for b in blocked or []:
            audit.append(conn, actor=actor, action="RECOMMENDATION_BLOCKED_INFEASIBLE",
                         subject=f"scope:{b['scope_key']}",
                         payload={
                             "sku": b["sku"],
                             "scope_key": b["scope_key"],
                             "as_of_date": b["as_of_date"],
                             "fallback_option": b["fallback_option"],
                             "reason": b["reason"],
                             "policy_version": b["policy_version"],
                             "policy_sha256": b["policy_sha256"],
                             "recommendation_evidence_fingerprint": b.get("recommendation_evidence_fingerprint"),
                         })
            blocked_logged += 1

        if quarantined:
            audit.append(conn, actor=actor, action="OBSERVATIONS_QUARANTINED",
                         subject=f"cycle:{cycle_id or 'unknown'}",
                         payload={
                             "as_of_date": as_of.isoformat() if as_of else None,
                             "counts": quarantine_counts or {},
                             "total": len(quarantined),
                             "items": quarantined[:50],
                         })

    return {
        "emitted": emitted,
        "skipped_duplicates": skipped,
        "revision_conflicts": conflicts,
        "invalidated": invalidated,
        "blocked_logged": blocked_logged,
    }
