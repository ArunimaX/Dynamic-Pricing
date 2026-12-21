"""emit: persist recommendations atomically (one transaction for everything).

Phase 1E guarantees:
- Per-SKU advisory locks serialize overlapping national price proposals across competitors.
- Exact same-day replay skips silently with zero duplicate writes.
- Changed same-day evidence under the existing ON CONFLICT key records a durable
  recs.revision_conflict and RECOMMENDATION/REVISION_CONFLICT audit row WITHOUT
  mutating existing approved or historical recommendations in place.
- Infeasible fallback HOLD items are recorded as auditable exclusions, never PENDING.
"""
import hashlib
import json
from datetime import date
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Engine, text

from contracts import Recommendation
from infra import audit

INSERT_REC = text("""
INSERT INTO recs.recommendation
  (id, cycle_id, agent, action_type, scope_key, scope, proposal, evidence, constraints_checked,
   confidence, narrative, narrative_source, model_versions, data_snapshot_id, as_of_date,
   schema_version, expires_at, policy_sha256, data_fingerprint, content_checksum)
VALUES
  (:id, :cycle_id, :agent, :action_type, :scope_key, CAST(:scope AS jsonb), CAST(:proposal AS jsonb),
   CAST(:evidence AS jsonb), CAST(:constraints AS jsonb), :confidence, :narrative, :narrative_source,
   CAST(:model_versions AS jsonb), :data_snapshot_id, :as_of_date, :schema_version, :expires_at,
   :policy_sha256, :data_fingerprint, :content_checksum)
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
    data_fingerprint: str | None,
) -> str:
    sorted_impacts = sorted(
        impacts, key=lambda i: (str(i.get("option_name", "")), str(i.get("metric", "")))
    )
    payload = {
        "as_of_date": as_of_date,
        "policy_sha256": policy_sha256,
        "data_fingerprint": data_fingerprint,
        "proposal": proposal,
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
) -> dict[str, Any]:
    emitted: list[str] = []
    skipped = 0
    conflicts: list[dict[str, Any]] = []
    blocked_logged = 0

    ordered_recs = sorted(recs, key=lambda r: (str(r.scope.get("sku", "")), r.scope_key))
    lock_skus = sorted({str(r.scope.get("sku", "")) for r in ordered_recs if r.scope.get("sku")})

    with engine.begin() as conn:
        for sku in lock_skus:
            lock_sku(conn, sku)
        for log in llm_logs:
            conn.execute(INSERT_LLM_LOG, {"id": uuid4(), **log})
        for r in ordered_recs:
            d = r.model_dump(mode="json")
            policy_sha = r.proposal.get("policy_sha256")
            data_fp = r.proposal.get("data_fingerprint") or None
            c_checksum = _semantic_checksum(
                proposal=d["proposal"],
                constraints_checked=d["constraints_checked"],
                impacts=d["expected_impact"],
                as_of_date=r.as_of_date.isoformat(),
                policy_sha256=policy_sha,
                data_fingerprint=data_fp,
            )
            rid = conn.execute(INSERT_REC, {
                "id": r.id, "cycle_id": r.cycle_id, "agent": r.agent, "action_type": r.action_type.value,
                "scope_key": r.scope_key, "scope": json.dumps(d["scope"]), "proposal": json.dumps(d["proposal"]),
                "evidence": json.dumps(d["evidence"]), "constraints": json.dumps(d["constraints_checked"]),
                "confidence": r.confidence, "narrative": r.narrative, "narrative_source": r.narrative_source.value,
                "model_versions": json.dumps(d["model_versions"]), "data_snapshot_id": r.data_snapshot_id,
                "as_of_date": r.as_of_date, "schema_version": r.schema_version, "expires_at": r.expires_at,
                "policy_sha256": policy_sha, "data_fingerprint": data_fp, "content_checksum": c_checksum,
            }).scalar()
            if rid is None:
                existing = conn.execute(text("""
                    SELECT id, status, data_snapshot_id, policy_sha256, data_fingerprint,
                           content_checksum, proposal, constraints_checked
                    FROM recs.recommendation
                    WHERE agent = :agent AND action_type = :action_type
                      AND scope_key = :scope_key AND as_of_date = :as_of_date
                    FOR UPDATE"""), {
                    "agent": r.agent,
                    "action_type": r.action_type.value,
                    "scope_key": r.scope_key,
                    "as_of_date": r.as_of_date,
                }).mappings().one()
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
                        data_fingerprint=existing["data_fingerprint"],
                    )
                if existing_fp == c_checksum:
                    skipped += 1
                    continue

                reason = "changed same-day evidence or policy under existing recommendation key"
                if existing["data_fingerprint"] != data_fp:
                    reason = "data_fingerprint changed for same-day recommendation"
                elif existing["policy_sha256"] != policy_sha:
                    reason = "policy_sha256 changed for same-day recommendation"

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
                        "data_fingerprint": data_fp,
                        "policy_sha256": policy_sha,
                        "recommended_option": r.proposal["recommended_option"],
                        "new_price": r.proposal["new_price"],
                    }),
                }).scalar()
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
                                  "policy_sha256": policy_sha, "data_fingerprint": data_fp})
            emitted.append(str(r.id))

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
                             "data_fingerprint": b["data_fingerprint"],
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
        "blocked_logged": blocked_logged,
    }
