-- Phase 5: Promotion Optimization Agent schema (TCS FR-4.02)
-- Forward-only migration. Never edits migrations 001..020.

CREATE SCHEMA IF NOT EXISTS promotion;

CREATE TABLE IF NOT EXISTS promotion.campaign (
    campaign_id UUID PRIMARY KEY,
    campaign_ref TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision >= 1),
    world_version TEXT NOT NULL,
    scenario_id TEXT NOT NULL,
    category TEXT NOT NULL,
    sku TEXT NOT NULL,
    store_scope TEXT NOT NULL,
    mechanic TEXT NOT NULL CHECK (mechanic IN ('TPR', 'MULTIBUY', 'BUNDLE', 'LOYALTY_OFFER')),
    window_start DATE NOT NULL,
    window_end DATE NOT NULL,
    business_timezone TEXT NOT NULL DEFAULT 'Europe/London',
    regular_price NUMERIC(12, 4) NOT NULL CHECK (regular_price > 0),
    promo_price NUMERIC(12, 4) NOT NULL CHECK (promo_price > 0),
    currency TEXT NOT NULL DEFAULT 'GBP',
    discount_pct NUMERIC(8, 4) NOT NULL CHECK (discount_pct >= 0 AND discount_pct <= 100),
    incremental_fixed_cost NUMERIC(14, 4) NOT NULL DEFAULT 0 CHECK (incremental_fixed_cost >= 0),
    available_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (window_end > window_start),
    UNIQUE (world_version, scenario_id, campaign_ref, revision)
);

CREATE TABLE IF NOT EXISTS promotion.funding_term (
    funding_id UUID PRIMARY KEY,
    campaign_id UUID REFERENCES promotion.campaign(campaign_id),
    world_version TEXT NOT NULL,
    scenario_id TEXT NOT NULL,
    sku TEXT NOT NULL,
    supplier_name TEXT NOT NULL,
    per_unit_funding NUMERIC(12, 4) NOT NULL CHECK (per_unit_funding >= 0),
    cap_amount NUMERIC(14, 4) CHECK (cap_amount IS NULL OR cap_amount >= 0),
    currency TEXT NOT NULL DEFAULT 'GBP',
    verified BOOLEAN NOT NULL DEFAULT false,
    valid_from DATE NOT NULL,
    valid_to DATE,
    evidence_origin TEXT NOT NULL DEFAULT 'ASSUMPTION',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS promotion.historical_performance (
    record_id UUID PRIMARY KEY,
    world_version TEXT NOT NULL,
    scenario_id TEXT NOT NULL,
    sku TEXT NOT NULL,
    store_scope TEXT NOT NULL,
    window_start DATE NOT NULL,
    window_end DATE NOT NULL,
    mechanic TEXT NOT NULL CHECK (mechanic IN ('TPR', 'MULTIBUY', 'BUNDLE', 'LOYALTY_OFFER')),
    regular_price NUMERIC(12, 4) NOT NULL CHECK (regular_price > 0),
    effective_price NUMERIC(12, 4) NOT NULL CHECK (effective_price > 0),
    observed_units INTEGER CHECK (observed_units IS NULL OR observed_units >= 0),
    observed_revenue NUMERIC(14, 4) CHECK (observed_revenue IS NULL OR observed_revenue >= 0),
    stockout_exposed BOOLEAN,
    classification TEXT NOT NULL DEFAULT 'HISTORICAL_OBSERVED' CHECK (classification = 'HISTORICAL_OBSERVED'),
    knowledge_cutoff TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (window_end > window_start)
);

CREATE TABLE IF NOT EXISTS promotion.agent_run (
    run_id UUID PRIMARY KEY,
    agent_version TEXT NOT NULL,
    world_version TEXT NOT NULL,
    scenario_id TEXT NOT NULL,
    business_date DATE NOT NULL,
    policy_version TEXT NOT NULL,
    policy_digest TEXT NOT NULL,
    status TEXT NOT NULL,
    recommendation_count INTEGER NOT NULL DEFAULT 0 CHECK (recommendation_count >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS promotion.recommendation (
    recommendation_id UUID PRIMARY KEY,
    run_id UUID NOT NULL REFERENCES promotion.agent_run(run_id),
    world_version TEXT NOT NULL,
    scenario_id TEXT NOT NULL,
    campaign_ref TEXT NOT NULL,
    campaign_revision INTEGER NOT NULL CHECK (campaign_revision >= 1),
    category TEXT NOT NULL,
    sku TEXT NOT NULL,
    store_scope TEXT NOT NULL,
    business_date DATE NOT NULL,
    knowledge_cutoff TIMESTAMPTZ NOT NULL,
    window_start DATE NOT NULL,
    window_end DATE NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('RETAIN_BASELINE', 'PROPOSE_PROMOTION', 'ESCALATE_REVIEW', 'VETO_MARGIN', 'VETO_STOCK', 'VETO_POLICY')),
    recommended_discount_pct NUMERIC(8, 4) NOT NULL CHECK (recommended_discount_pct >= 0 AND recommended_discount_pct <= 100),
    recommended_promo_price NUMERIC(12, 4) NOT NULL CHECK (recommended_promo_price > 0),
    regular_price NUMERIC(12, 4) NOT NULL CHECK (regular_price > 0),
    currency TEXT NOT NULL DEFAULT 'GBP',
    net_contribution NUMERIC(14, 4) NOT NULL,
    delta_vs_baseline NUMERIC(14, 4) NOT NULL,
    conservative_delta NUMERIC(14, 4) NOT NULL,
    upside_delta NUMERIC(14, 4) NOT NULL,
    break_even_units INTEGER,
    first_strictly_profitable_units INTEGER,
    available_stock_units INTEGER NOT NULL CHECK (available_stock_units >= 0),
    fulfilled_units INTEGER NOT NULL CHECK (fulfilled_units >= 0),
    unmet_demand_units INTEGER NOT NULL CHECK (unmet_demand_units >= 0),
    funding_applied NUMERIC(14, 4) NOT NULL DEFAULT 0 CHECK (funding_applied >= 0),
    incremental_fixed_cost NUMERIC(14, 4) NOT NULL DEFAULT 0 CHECK (incremental_fixed_cost >= 0),
    requires_escalation BOOLEAN NOT NULL DEFAULT false,
    reason_codes JSONB NOT NULL DEFAULT '[]'::jsonb,
    alternatives_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    explanation TEXT NOT NULL,
    policy_version TEXT NOT NULL,
    policy_digest TEXT NOT NULL,
    calculation_version TEXT NOT NULL,
    evidence_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
    evidence_fingerprint TEXT NOT NULL,
    content_checksum TEXT NOT NULL,
    impact_classification TEXT NOT NULL DEFAULT 'ESTIMATE' CHECK (impact_classification = 'ESTIMATE'),
    execution_status TEXT NOT NULL DEFAULT 'DISABLED_NO_PROMOTION_EXECUTED' CHECK (execution_status = 'DISABLED_NO_PROMOTION_EXECUTED'),
    status TEXT NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING', 'APPROVED', 'REJECTED', 'SUPERSEDED')),
    idempotency_key TEXT UNIQUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (window_end > window_start)
);

CREATE INDEX IF NOT EXISTS ix_promo_rec_scope_status
    ON promotion.recommendation (world_version, scenario_id, sku, store_scope, status, created_at DESC);

CREATE TABLE IF NOT EXISTS promotion.decision (
    decision_id UUID PRIMARY KEY,
    recommendation_id UUID NOT NULL UNIQUE REFERENCES promotion.recommendation(recommendation_id),
    decision TEXT NOT NULL CHECK (decision IN ('APPROVED', 'REJECTED')),
    decided_by TEXT NOT NULL,
    decided_role TEXT NOT NULL,
    reason TEXT NOT NULL,
    shown_checksum TEXT NOT NULL,
    acknowledged_estimate BOOLEAN NOT NULL DEFAULT false,
    acknowledged_risks BOOLEAN NOT NULL DEFAULT false,
    decided_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS promotion.budget_reservation (
    reservation_id UUID PRIMARY KEY,
    recommendation_id UUID NOT NULL UNIQUE REFERENCES promotion.recommendation(recommendation_id),
    category TEXT NOT NULL,
    world_version TEXT NOT NULL,
    scenario_id TEXT NOT NULL,
    reserved_amount NUMERIC(14, 4) NOT NULL CHECK (reserved_amount >= 0),
    currency TEXT NOT NULL DEFAULT 'GBP',
    status TEXT NOT NULL DEFAULT 'RESERVED' CHECK (status IN ('RESERVED', 'RELEASED', 'EXPIRED')),
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Immutability triggers on promotion.recommendation
CREATE OR REPLACE FUNCTION promotion.guard_recommendation_update()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'promotion.recommendation is append-only; DELETE is forbidden';
    END IF;
    IF OLD.status <> 'PENDING' AND NEW.status <> OLD.status THEN
        RAISE EXCEPTION 'cannot reverse terminal promotion recommendation status from % to %', OLD.status, NEW.status;
    END IF;
    IF NEW.evidence_fingerprint IS DISTINCT FROM OLD.evidence_fingerprint
       OR NEW.content_checksum IS DISTINCT FROM OLD.content_checksum
       OR NEW.net_contribution IS DISTINCT FROM OLD.net_contribution
       OR NEW.delta_vs_baseline IS DISTINCT FROM OLD.delta_vs_baseline
       OR NEW.conservative_delta IS DISTINCT FROM OLD.conservative_delta
       OR NEW.alternatives_json IS DISTINCT FROM OLD.alternatives_json
       OR NEW.evidence_ids IS DISTINCT FROM OLD.evidence_ids
       OR NEW.campaign_ref IS DISTINCT FROM OLD.campaign_ref
       OR NEW.campaign_revision IS DISTINCT FROM OLD.campaign_revision THEN
        RAISE EXCEPTION 'immutable fields of promotion.recommendation cannot be modified';
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_guard_promo_rec ON promotion.recommendation;
CREATE TRIGGER trg_guard_promo_rec
    BEFORE UPDATE OR DELETE ON promotion.recommendation
    FOR EACH ROW EXECUTE FUNCTION promotion.guard_recommendation_update();

-- Append-only guard on promotion.decision
CREATE OR REPLACE FUNCTION promotion.guard_decision_append_only()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'promotion.decision is append-only; % is forbidden', TG_OP;
END;
$$;

DROP TRIGGER IF EXISTS trg_guard_promo_decision ON promotion.decision;
CREATE TRIGGER trg_guard_promo_decision
    BEFORE UPDATE OR DELETE ON promotion.decision
    FOR EACH ROW EXECUTE FUNCTION promotion.guard_decision_append_only();

-- TRUNCATE guards matching migration 020 convention
CREATE OR REPLACE FUNCTION promotion.block_truncate()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'TRUNCATE is forbidden on append-only table %.%', TG_TABLE_SCHEMA, TG_TABLE_NAME;
END;
$$;

DROP TRIGGER IF EXISTS trg_block_truncate_promo_rec ON promotion.recommendation;
CREATE TRIGGER trg_block_truncate_promo_rec
    BEFORE TRUNCATE ON promotion.recommendation
    FOR EACH STATEMENT EXECUTE FUNCTION promotion.block_truncate();

DROP TRIGGER IF EXISTS trg_block_truncate_promo_decision ON promotion.decision;
CREATE TRIGGER trg_block_truncate_promo_decision
    BEFORE TRUNCATE ON promotion.decision
    FOR EACH STATEMENT EXECUTE FUNCTION promotion.block_truncate();
