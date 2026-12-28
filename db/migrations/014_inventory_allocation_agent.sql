-- 014: Phase 2D Inventory Allocation Agent schema (TCS FR-4.03).
-- Forward-only migration; never modifies migrations 001 through 013.
-- Recommendations NEVER execute actual stock movements or purchase orders.

CREATE TABLE IF NOT EXISTS inventory.agent_run (
    run_id                uuid PRIMARY KEY,
    agent_id              text NOT NULL DEFAULT 'inventory_allocation_agent',
    agent_version         text NOT NULL,
    world_version         text NOT NULL,
    scenario_id           text NOT NULL DEFAULT 'baseline',
    origin_date           date NOT NULL,
    status                text NOT NULL,
    opportunity_count     integer NOT NULL DEFAULT 0 CHECK (opportunity_count >= 0),
    recommendation_count  integer NOT NULL DEFAULT 0 CHECK (recommendation_count >= 0),
    policy_version        text NOT NULL,
    created_at            timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS inventory.recommendation (
    recommendation_id         uuid PRIMARY KEY,
    run_id                    uuid NOT NULL REFERENCES inventory.agent_run(run_id),
    agent_id                  text NOT NULL,
    agent_version             text NOT NULL,
    world_version             text NOT NULL,
    scenario_id               text NOT NULL DEFAULT 'baseline',
    sku                       text NOT NULL,
    source_location_id        text,
    destination_location_id   text NOT NULL,
    origin_date               date NOT NULL,
    action_type               text NOT NULL CHECK (action_type IN (
        'HOLD', 'TRANSFER', 'REPLENISH', 'TRANSFER_AND_REPLENISH',
        'REVIEW_REQUIRED', 'INSUFFICIENT_EVIDENCE'
    )),
    proposed_qty              integer NOT NULL CHECK (proposed_qty >= 0),
    residual_shortage_qty     integer NOT NULL DEFAULT 0 CHECK (residual_shortage_qty >= 0),
    case_pack_qty             integer NOT NULL DEFAULT 1 CHECK (case_pack_qty >= 1),
    stock_feasible            boolean NOT NULL,
    risk_classification       text NOT NULL,
    financial_status          text NOT NULL,
    impact                    jsonb NOT NULL DEFAULT '{}'::jsonb,
    status                    text NOT NULL DEFAULT 'PENDING' CHECK (status IN (
        'PENDING', 'APPROVED', 'REJECTED', 'EXPIRED', 'SUPERSEDED', 'BLOCKED'
    )),
    execution_status          text NOT NULL DEFAULT 'DISABLED_NO_STOCK_MOVED'
        CHECK (execution_status = 'DISABLED_NO_STOCK_MOVED'),
    explanation               text NOT NULL DEFAULT '',
    explanation_source        text NOT NULL DEFAULT 'template' CHECK (explanation_source IN ('template', 'llm')),
    policy_version            text NOT NULL,
    calculation_version       text NOT NULL,
    evidence_fingerprint      text NOT NULL CHECK (evidence_fingerprint ~ '^[0-9a-f]{64}$'),
    content_checksum          text NOT NULL CHECK (content_checksum ~ '^[0-9a-f]{64}$'),
    requires_human_approval   boolean NOT NULL DEFAULT true,
    estimation_flag           text NOT NULL DEFAULT 'ESTIMATE' CHECK (estimation_flag = 'ESTIMATE'),
    reason_codes              text[] NOT NULL DEFAULT '{}'::text[],
    assumptions               text[] NOT NULL DEFAULT '{}'::text[],
    idempotency_key           text NOT NULL UNIQUE,
    expires_at                timestamptz NOT NULL,
    created_at                timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_inv_rec_lookup
    ON inventory.recommendation (world_version, scenario_id, status, origin_date DESC);

CREATE TABLE IF NOT EXISTS inventory.approval (
    approval_id           uuid PRIMARY KEY,
    recommendation_id     uuid NOT NULL UNIQUE REFERENCES inventory.recommendation(recommendation_id),
    actor_id              text NOT NULL,
    actor_role            text NOT NULL,
    outcome               text NOT NULL CHECK (outcome IN ('APPROVED', 'REJECTED')),
    reason                text NOT NULL CHECK (char_length(trim(reason)) >= 3),
    shown_checksum        text NOT NULL CHECK (shown_checksum ~ '^[0-9a-f]{64}$'),
    risk_acknowledged     boolean NOT NULL DEFAULT false,
    execution_status      text NOT NULL DEFAULT 'DISABLED_NO_STOCK_MOVED'
        CHECK (execution_status = 'DISABLED_NO_STOCK_MOVED'),
    decided_at            timestamptz NOT NULL DEFAULT now()
);
