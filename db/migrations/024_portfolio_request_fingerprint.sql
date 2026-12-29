-- Migration 024: Portfolio immutable request_fingerprint (R03) and typed promotion response evidence (R05).
-- Forward-only. Does not alter historical migrations 001-023.

BEGIN;

ALTER TABLE promotion.portfolio_plan
    ADD COLUMN IF NOT EXISTS request_fingerprint TEXT;

UPDATE promotion.portfolio_plan
SET request_fingerprint = evidence_fingerprint
WHERE request_fingerprint IS NULL;

CREATE INDEX IF NOT EXISTS idx_portfolio_plan_req_fp
    ON promotion.portfolio_plan (world_version, scenario_id, category, request_fingerprint);

-- Typed promotion-response evidence for autonomous --discover planning (R05).
-- Never mixes public research data or eval.parquet into operational synthetic worlds.
CREATE TABLE IF NOT EXISTS promotion.response_evidence (
    evidence_id          UUID PRIMARY KEY,
    world_version        TEXT NOT NULL,
    scenario_id          TEXT NOT NULL,
    sku                  TEXT NOT NULL,
    store_scope          TEXT NOT NULL DEFAULT 'ALL',
    window_start         DATE NOT NULL,
    window_end           DATE NOT NULL,
    duration_days        INTEGER NOT NULL,
    discount_pct         NUMERIC(7, 4) NOT NULL,
    baseline_units       INTEGER NOT NULL CHECK (baseline_units >= 0),
    expected_demand      INTEGER NOT NULL CHECK (expected_demand >= 0),
    incremental_fixed_cost NUMERIC(12, 4) NOT NULL DEFAULT 0 CHECK (incremental_fixed_cost >= 0),
    model_version        TEXT NOT NULL,
    evidence_origin      TEXT NOT NULL CHECK (evidence_origin IN ('SYNTHETIC_DEMO', 'EMPIRICAL_VALIDATED', 'ASSUMPTION')),
    knowledge_cutoff     TIMESTAMPTZ NOT NULL,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT response_evidence_window_chk CHECK (window_end > window_start),
    CONSTRAINT response_evidence_duration_chk CHECK (duration_days = (window_end - window_start)),
    CONSTRAINT response_evidence_discount_chk CHECK (discount_pct > 0 AND discount_pct < 100),
    CONSTRAINT response_evidence_unique_key UNIQUE (
        world_version, scenario_id, sku, store_scope,
        window_start, window_end, discount_pct, model_version
    )
);

CREATE INDEX IF NOT EXISTS idx_response_evidence_lookup
    ON promotion.response_evidence (world_version, scenario_id, sku, store_scope, knowledge_cutoff);

COMMIT;
