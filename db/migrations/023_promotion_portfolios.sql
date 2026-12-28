-- Phase 5-FINAL: Additive planning cycles and multi-product promotion portfolios.
-- Forward-only migration; never edits migrations 001..022.

CREATE TABLE IF NOT EXISTS promotion.planning_cycle (
    cycle_id       text PRIMARY KEY CHECK (length(trim(cycle_id)) > 0),
    world_version  text NOT NULL,
    scenario_id    text NOT NULL,
    category       text NOT NULL,
    cycle_start    date NOT NULL,
    cycle_end      date NOT NULL,
    budget_limit   numeric(14, 4) NOT NULL CHECK (budget_limit >= 0),
    currency       char(3) NOT NULL DEFAULT 'GBP' CHECK (currency ~ '^[A-Z]{3}$'),
    status         text NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE', 'CLOSED')),
    created_at     timestamptz NOT NULL DEFAULT now(),
    CHECK (cycle_end > cycle_start),
    UNIQUE (world_version, scenario_id, category, cycle_start, cycle_end)
);

ALTER TABLE promotion.recommendation
    ADD COLUMN IF NOT EXISTS cycle_id text REFERENCES promotion.planning_cycle(cycle_id);

ALTER TABLE promotion.budget_reservation
    ADD COLUMN IF NOT EXISTS cycle_id text REFERENCES promotion.planning_cycle(cycle_id);

CREATE INDEX IF NOT EXISTS ix_promo_res_cycle_cat
    ON promotion.budget_reservation (world_version, scenario_id, category, currency, cycle_id, status);

CREATE TABLE IF NOT EXISTS promotion.portfolio_plan (
    plan_id                   uuid PRIMARY KEY,
    run_id                    uuid NOT NULL REFERENCES promotion.agent_run(run_id),
    cycle_id                  text REFERENCES promotion.planning_cycle(cycle_id),
    world_version             text NOT NULL,
    scenario_id               text NOT NULL,
    category                  text NOT NULL,
    currency                  char(3) NOT NULL DEFAULT 'GBP' CHECK (currency ~ '^[A-Z]{3}$'),
    business_date             date NOT NULL,
    knowledge_cutoff          timestamptz NOT NULL,
    solver_used               text NOT NULL CHECK (solver_used IN ('EXACT_ENUMERATION', 'DETERMINISTIC_GREEDY_FALLBACK')),
    is_optimal_proven         boolean NOT NULL,
    states_evaluated          integer NOT NULL CHECK (states_evaluated >= 0),
    budget_limit              numeric(14, 4) NOT NULL CHECK (budget_limit >= 0),
    budget_used               numeric(14, 4) NOT NULL CHECK (budget_used >= 0),
    total_delta_vs_baseline   numeric(14, 4) NOT NULL,
    total_conservative_delta  numeric(14, 4) NOT NULL,
    selected_count            integer NOT NULL CHECK (selected_count >= 0),
    evaluated_count           integer NOT NULL CHECK (evaluated_count >= 0),
    policy_version            text NOT NULL,
    policy_digest             text NOT NULL,
    calculation_version       text NOT NULL,
    evidence_fingerprint      text NOT NULL CHECK (evidence_fingerprint ~ '^[0-9a-f]{64}$'),
    content_checksum          text NOT NULL CHECK (content_checksum ~ '^[0-9a-f]{64}$'),
    status                    text NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING', 'APPROVED', 'REJECTED', 'SUPERSEDED')),
    impact_classification     text NOT NULL DEFAULT 'ESTIMATE' CHECK (impact_classification = 'ESTIMATE'),
    execution_status          text NOT NULL DEFAULT 'DISABLED_NO_PROMOTION_EXECUTED' CHECK (execution_status = 'DISABLED_NO_PROMOTION_EXECUTED'),
    idempotency_key           text UNIQUE,
    created_at                timestamptz NOT NULL DEFAULT now(),
    CHECK (budget_used <= budget_limit)
);

CREATE INDEX IF NOT EXISTS ix_promo_portfolio_plan_lookup
    ON promotion.portfolio_plan (world_version, scenario_id, category, cycle_id, created_at DESC);

CREATE TABLE IF NOT EXISTS promotion.portfolio_line (
    line_id             uuid PRIMARY KEY,
    plan_id             uuid NOT NULL REFERENCES promotion.portfolio_plan(plan_id),
    recommendation_id   uuid REFERENCES promotion.recommendation(recommendation_id),
    candidate_id        text NOT NULL,
    sku                 text NOT NULL,
    store_scope         text NOT NULL,
    window_start        date NOT NULL,
    window_end          date NOT NULL,
    budget_exposure     numeric(14, 4) NOT NULL CHECK (budget_exposure >= 0),
    delta_vs_baseline   numeric(14, 4) NOT NULL,
    conservative_delta  numeric(14, 4) NOT NULL,
    eligible            boolean NOT NULL,
    is_selected         boolean NOT NULL,
    portfolio_rank      integer,
    veto_reasons        jsonb NOT NULL DEFAULT '[]'::jsonb,
    created_at          timestamptz NOT NULL DEFAULT now(),
    CHECK (window_end > window_start),
    UNIQUE (plan_id, candidate_id)
);

CREATE INDEX IF NOT EXISTS ix_promo_portfolio_line_plan
    ON promotion.portfolio_line (plan_id, is_selected, sku);

-- Immutability guards on promotion.portfolio_plan (only PENDING -> terminal status allowed)
CREATE OR REPLACE FUNCTION promotion.guard_portfolio_plan_mutation()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'promotion.portfolio_plan is append-only; DELETE is forbidden';
    END IF;
    IF OLD.status <> 'PENDING' AND NEW.status <> OLD.status THEN
        RAISE EXCEPTION 'cannot reverse terminal portfolio_plan status from % to %', OLD.status, NEW.status;
    END IF;
    IF NEW.plan_id IS DISTINCT FROM OLD.plan_id
       OR NEW.run_id IS DISTINCT FROM OLD.run_id
       OR NEW.cycle_id IS DISTINCT FROM OLD.cycle_id
       OR NEW.world_version IS DISTINCT FROM OLD.world_version
       OR NEW.scenario_id IS DISTINCT FROM OLD.scenario_id
       OR NEW.category IS DISTINCT FROM OLD.category
       OR NEW.currency IS DISTINCT FROM OLD.currency
       OR NEW.business_date IS DISTINCT FROM OLD.business_date
       OR NEW.knowledge_cutoff IS DISTINCT FROM OLD.knowledge_cutoff
       OR NEW.solver_used IS DISTINCT FROM OLD.solver_used
       OR NEW.is_optimal_proven IS DISTINCT FROM OLD.is_optimal_proven
       OR NEW.states_evaluated IS DISTINCT FROM OLD.states_evaluated
       OR NEW.budget_limit IS DISTINCT FROM OLD.budget_limit
       OR NEW.budget_used IS DISTINCT FROM OLD.budget_used
       OR NEW.total_delta_vs_baseline IS DISTINCT FROM OLD.total_delta_vs_baseline
       OR NEW.total_conservative_delta IS DISTINCT FROM OLD.total_conservative_delta
       OR NEW.selected_count IS DISTINCT FROM OLD.selected_count
       OR NEW.evaluated_count IS DISTINCT FROM OLD.evaluated_count
       OR NEW.policy_version IS DISTINCT FROM OLD.policy_version
       OR NEW.policy_digest IS DISTINCT FROM OLD.policy_digest
       OR NEW.calculation_version IS DISTINCT FROM OLD.calculation_version
       OR NEW.evidence_fingerprint IS DISTINCT FROM OLD.evidence_fingerprint
       OR NEW.content_checksum IS DISTINCT FROM OLD.content_checksum
       OR NEW.impact_classification IS DISTINCT FROM OLD.impact_classification
       OR NEW.execution_status IS DISTINCT FROM OLD.execution_status
       OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
       OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
        RAISE EXCEPTION 'immutable fields of promotion.portfolio_plan cannot be modified';
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_promo_portfolio_plan_guard ON promotion.portfolio_plan;
CREATE TRIGGER trg_promo_portfolio_plan_guard
    BEFORE UPDATE OR DELETE ON promotion.portfolio_plan
    FOR EACH ROW EXECUTE FUNCTION promotion.guard_portfolio_plan_mutation();

CREATE OR REPLACE FUNCTION promotion.forbid_truncate()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '%.% is append-only (TRUNCATE not allowed)', TG_TABLE_SCHEMA, TG_TABLE_NAME;
END;
$$;

DROP TRIGGER IF EXISTS trg_promo_portfolio_plan_no_truncate ON promotion.portfolio_plan;
CREATE TRIGGER trg_promo_portfolio_plan_no_truncate
    BEFORE TRUNCATE ON promotion.portfolio_plan
    FOR EACH STATEMENT EXECUTE FUNCTION promotion.forbid_truncate();

-- Full immutability on promotion.portfolio_line
CREATE OR REPLACE FUNCTION promotion.guard_portfolio_line_mutation()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'promotion.portfolio_line is append-only (% not allowed)', TG_OP;
END;
$$;

DROP TRIGGER IF EXISTS trg_promo_portfolio_line_guard ON promotion.portfolio_line;
CREATE TRIGGER trg_promo_portfolio_line_guard
    BEFORE UPDATE OR DELETE ON promotion.portfolio_line
    FOR EACH ROW EXECUTE FUNCTION promotion.guard_portfolio_line_mutation();

DROP TRIGGER IF EXISTS trg_promo_portfolio_line_no_truncate ON promotion.portfolio_line;
CREATE TRIGGER trg_promo_portfolio_line_no_truncate
    BEFORE TRUNCATE ON promotion.portfolio_line
    FOR EACH STATEMENT EXECUTE FUNCTION promotion.forbid_truncate();
