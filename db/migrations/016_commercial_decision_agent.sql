-- 016: Phase 2E Commercial Decision Agent schema (TCS FR-4.06).
-- Forward-only migration; never modifies migrations 001 through 015.
-- Decisions NEVER execute actual prices, stock transfers, or purchase orders.

CREATE SCHEMA IF NOT EXISTS commercial;

CREATE TABLE IF NOT EXISTS commercial.agent_run (
    run_id                uuid PRIMARY KEY,
    agent_id              text NOT NULL DEFAULT 'commercial_decision_agent',
    agent_version         text NOT NULL,
    world_version         text NOT NULL,
    scenario_id           text NOT NULL DEFAULT 'baseline',
    origin_date           date NOT NULL,
    status                text NOT NULL,
    recommendation_count  integer NOT NULL DEFAULT 0 CHECK (recommendation_count >= 0),
    policy_version        text NOT NULL,
    created_at            timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS commercial.recommendation (
    recommendation_id         uuid PRIMARY KEY,
    run_id                    uuid NOT NULL REFERENCES commercial.agent_run(run_id),
    agent_id                  text NOT NULL,
    agent_version             text NOT NULL,
    world_version             text NOT NULL,
    scenario_id               text NOT NULL DEFAULT 'baseline',
    sku                       text NOT NULL,
    category                  text NOT NULL,
    location_scope            text NOT NULL DEFAULT 'NATIONAL',
    origin_date               date NOT NULL,
    selected_action           text NOT NULL,
    alternatives              jsonb NOT NULL DEFAULT '[]'::jsonb,
    revenue_impact_vs_hold    numeric(14,2) NOT NULL DEFAULT 0,
    gross_margin_impact_vs_hold numeric(14,2) NOT NULL DEFAULT 0,
    net_contribution_low      numeric(14,2),
    net_contribution_high     numeric(14,2),
    stock_feasible            boolean NOT NULL,
    financial_status          text NOT NULL,
    risk_classification       text NOT NULL,
    assumption_sensitive      boolean NOT NULL DEFAULT false,
    escalation_required       boolean NOT NULL DEFAULT false,
    status                    text NOT NULL DEFAULT 'PENDING' CHECK (status IN (
        'PENDING', 'APPROVED', 'REJECTED', 'EXPIRED', 'SUPERSEDED', 'BLOCKED'
    )),
    execution_status          text NOT NULL DEFAULT 'DISABLED_NO_COMMERCIAL_ACTION_EXECUTED'
        CHECK (execution_status = 'DISABLED_NO_COMMERCIAL_ACTION_EXECUTED'),
    explanation               text NOT NULL DEFAULT '',
    explanation_source        text NOT NULL DEFAULT 'template' CHECK (explanation_source IN ('template', 'llm')),
    competitive_ref_id        uuid,
    inventory_ref_id          uuid,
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

CREATE INDEX IF NOT EXISTS ix_comm_rec_lookup
    ON commercial.recommendation (world_version, scenario_id, status, origin_date DESC);

CREATE TABLE IF NOT EXISTS commercial.approval (
    approval_id           uuid PRIMARY KEY,
    recommendation_id     uuid NOT NULL UNIQUE REFERENCES commercial.recommendation(recommendation_id),
    actor_id              text NOT NULL,
    actor_role            text NOT NULL,
    outcome               text NOT NULL CHECK (outcome IN ('APPROVED', 'REJECTED')),
    reason                text NOT NULL CHECK (char_length(trim(reason)) >= 3),
    shown_checksum        text NOT NULL CHECK (shown_checksum ~ '^[0-9a-f]{64}$'),
    risk_acknowledged     boolean NOT NULL DEFAULT false,
    execution_status      text NOT NULL DEFAULT 'DISABLED_NO_COMMERCIAL_ACTION_EXECUTED'
        CHECK (execution_status = 'DISABLED_NO_COMMERCIAL_ACTION_EXECUTED'),
    decided_at            timestamptz NOT NULL DEFAULT now()
);
