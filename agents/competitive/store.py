"""emit: persist recommendations atomically (one transaction for everything)."""
import json
from collections.abc import Callable
from typing import Any
from uuid import uuid4

from sqlalchemy import Engine, text

from contracts import Recommendation

INSERT_REC = text("""
INSERT INTO recs.recommendation
  (id, cycle_id, agent, action_type, scope_key, scope, proposal, evidence, constraints_checked,
   confidence, narrative, narrative_source, model_versions, data_snapshot_id, as_of_date,
   schema_version, expires_at)
VALUES
  (:id, :cycle_id, :agent, :action_type, :scope_key, CAST(:scope AS jsonb), CAST(:proposal AS jsonb),
   CAST(:evidence AS jsonb), CAST(:constraints AS jsonb), :confidence, :narrative, :narrative_source,
   CAST(:model_versions AS jsonb), :data_snapshot_id, :as_of_date, :schema_version, :expires_at)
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


def save(engine: Engine, recs: list[Recommendation], llm_logs: list[dict[str, Any]], *, actor: str,
         audit_append: Callable[..., str]) -> tuple[list[str], int]:
    emitted: list[str] = []
    skipped = 0
    with engine.begin() as conn:
        for log in llm_logs:
            conn.execute(INSERT_LLM_LOG, {"id": uuid4(), **log})
        for r in recs:
            d = r.model_dump(mode="json")
            rid = conn.execute(INSERT_REC, {
                "id": r.id, "cycle_id": r.cycle_id, "agent": r.agent, "action_type": r.action_type.value,
                "scope_key": r.scope_key, "scope": json.dumps(d["scope"]), "proposal": json.dumps(d["proposal"]),
                "evidence": json.dumps(d["evidence"]), "constraints": json.dumps(d["constraints_checked"]),
                "confidence": r.confidence, "narrative": r.narrative, "narrative_source": r.narrative_source.value,
                "model_versions": json.dumps(d["model_versions"]), "data_snapshot_id": r.data_snapshot_id,
                "as_of_date": r.as_of_date, "schema_version": r.schema_version, "expires_at": r.expires_at,
            }).scalar()
            if rid is None:            # same agent/scope/day already recommended → idempotent skip
                skipped += 1
                continue
            for i in r.expected_impact:
                conn.execute(INSERT_IMPACT, {"id": uuid4(), "rid": r.id, **i.model_dump(mode="python"),
                                             "kind": i.kind.value})
            audit_append(conn, actor=actor, action="RECOMMENDATION_CREATED", subject=f"recommendation:{r.id}",
                         payload={"scope_key": r.scope_key, "action_type": r.action_type.value,
                                  "recommended_option": r.proposal["recommended_option"],
                                  "model_versions": r.model_versions, "data_snapshot_id": r.data_snapshot_id})
            emitted.append(str(r.id))
    return emitted, skipped
