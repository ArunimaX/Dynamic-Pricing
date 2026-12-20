-- 002: what the agents write (recs), what humans decide (decisions),
-- the tamper-evident audit trail (audit) and the LLM call log (llm).

CREATE TABLE recs.recommendation (
    id                  uuid PRIMARY KEY,
    cycle_id            uuid NOT NULL,
    agent               text NOT NULL,
    action_type         text NOT NULL CHECK (action_type IN (
                            'SUPPLIER_COST_REVIEW','PRICE_CHANGE','PROMOTION_PLAN','TRANSFER',
                            'REPLENISH','COMPETITIVE_RESPONSE','TARGETED_OFFER','HOLD')),
    scope_key           text NOT NULL,              -- e.g. "sku=OIL-001|competitor=DISC"
    scope               jsonb NOT NULL,
    proposal            jsonb NOT NULL,
    evidence            jsonb NOT NULL,
    constraints_checked jsonb NOT NULL,
    confidence          numeric(4,3) NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    narrative           text,
    narrative_source    text NOT NULL CHECK (narrative_source IN ('template', 'llm')),
    model_versions      jsonb NOT NULL,
    data_snapshot_id    text NOT NULL,
    as_of_date          date NOT NULL,
    schema_version      text NOT NULL,
    status              text NOT NULL DEFAULT 'PENDING'
                            CHECK (status IN ('PENDING', 'APPROVED', 'REJECTED', 'EXPIRED')),
    created_at          timestamptz NOT NULL DEFAULT now(),
    expires_at          timestamptz NOT NULL,
    -- Re-running the agent for the same day must not create duplicates (idempotency)
    UNIQUE (agent, action_type, scope_key, as_of_date)
);

-- MVP-6: every impact number carries its KIND, enforced by the database.
CREATE TABLE recs.impact (
    id                 uuid PRIMARY KEY,
    recommendation_id  uuid NOT NULL REFERENCES recs.recommendation(id) ON DELETE CASCADE,
    option_name        text NOT NULL,     -- which response option this impact belongs to
    metric             text NOT NULL,     -- revenue, gross_margin, units
    kind               text NOT NULL CHECK (kind IN ('ESTIMATE','SIMULATED_ACTUAL','HISTORICAL_ACTUAL')),
    p10                numeric(14,2),
    p50                numeric(14,2) NOT NULL,
    p90                numeric(14,2),
    unit               text NOT NULL,
    method             text NOT NULL,
    model_version      text NOT NULL,
    as_of              timestamptz NOT NULL
);
CREATE INDEX ix_impact_rec ON recs.impact (recommendation_id);

-- MVP-2: approvals persisted. One decision per recommendation.
CREATE TABLE decisions.approval (
    id                 uuid PRIMARY KEY,
    recommendation_id  uuid NOT NULL UNIQUE REFERENCES recs.recommendation(id),
    actor              text NOT NULL,
    outcome            text NOT NULL CHECK (outcome IN ('APPROVED', 'REJECTED')),
    reason             text NOT NULL CHECK (length(trim(reason)) >= 3),
    shown_checksum     text NOT NULL,     -- sha256 of exactly what the reviewer saw
    decided_at         timestamptz NOT NULL DEFAULT now()
);

-- DP-4 / MVP-2: append-only audit log. Each row stores the previous row's hash,
-- so editing any old row breaks the chain and the verifier detects it.
CREATE TABLE audit.log (
    seq        bigserial PRIMARY KEY,
    prev_hash  text NOT NULL,
    hash       text NOT NULL UNIQUE,
    actor      text NOT NULL,
    action     text NOT NULL,
    subject    text NOT NULL,
    payload    jsonb NOT NULL,
    ts         timestamptz NOT NULL
);

CREATE OR REPLACE FUNCTION audit.forbid_change() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'audit.log is append-only (% not allowed)', TG_OP;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER audit_log_append_only
    BEFORE UPDATE OR DELETE ON audit.log
    FOR EACH ROW EXECUTE FUNCTION audit.forbid_change();

-- NFR-06/07: every LLM call is logged (model, tokens, latency, outcome)
CREATE TABLE llm.call_log (
    id               uuid PRIMARY KEY,
    agent            text NOT NULL,
    prompt_id        text NOT NULL,
    prompt_hash      text NOT NULL,
    model            text NOT NULL,
    input_tokens     integer,
    output_tokens    integer,
    latency_ms       integer NOT NULL,
    status           text NOT NULL CHECK (status IN ('OK', 'UNGROUNDED', 'ERROR', 'SKIPPED_BUDGET')),
    output           text,
    error            text,
    created_at       timestamptz NOT NULL DEFAULT now()
);
