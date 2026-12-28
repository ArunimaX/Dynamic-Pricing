-- 017: Phase 3 Commodity Intelligence Agent schema (TCS FR-4.01).
-- Forward-only additive migration; never modifies migrations 001 through 016.
-- Recommendations NEVER execute procurement contracts, supplier orders, stock moves, or retail prices.

CREATE SCHEMA IF NOT EXISTS commodity;

CREATE OR REPLACE FUNCTION commodity.forbid_change() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION '%.% is append-only/immutable (% not allowed)', TG_TABLE_SCHEMA, TG_TABLE_NAME, TG_OP;
END;
$$ LANGUAGE plpgsql;

CREATE TABLE IF NOT EXISTS commodity.instrument (
    commodity_id     text PRIMARY KEY CHECK (length(trim(commodity_id)) > 0),
    name             text NOT NULL,
    category         text NOT NULL,
    grade            text NOT NULL DEFAULT 'STANDARD',
    market           text NOT NULL DEFAULT 'GLOBAL',
    canonical_unit   text NOT NULL,
    quote_currency   char(3) NOT NULL CHECK (quote_currency ~ '^[A-Z]{3}$'),
    source_id        text NOT NULL,
    source_quality   text NOT NULL DEFAULT 'SYNTHETIC' CHECK (source_quality IN ('HIGH', 'MEDIUM', 'LOW', 'SYNTHETIC')),
    density_kg_per_l numeric(10,4) CHECK (density_kg_per_l IS NULL OR density_kg_per_l > 0),
    valid_from       date NOT NULL,
    valid_to         date,
    created_at       timestamptz NOT NULL DEFAULT now(),
    CHECK (valid_to IS NULL OR valid_to >= valid_from)
);

CREATE TABLE IF NOT EXISTS commodity.fx_quote (
    fx_quote_id     uuid PRIMARY KEY,
    base_currency   char(3) NOT NULL CHECK (base_currency ~ '^[A-Z]{3}$'),
    quote_currency  char(3) NOT NULL CHECK (quote_currency ~ '^[A-Z]{3}$'),
    rate            numeric(14,6) NOT NULL CHECK (rate > 0),
    effective_date  date NOT NULL,
    available_at    timestamptz NOT NULL,
    source_id       text NOT NULL,
    evidence_origin text NOT NULL DEFAULT 'SYNTHETIC_FEED',
    created_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (base_currency, quote_currency, effective_date, source_id, available_at)
);
CREATE INDEX IF NOT EXISTS ix_comm_fx_pit
    ON commodity.fx_quote (base_currency, quote_currency, effective_date DESC, available_at DESC);

CREATE TABLE IF NOT EXISTS commodity.market_quote (
    quote_id             uuid PRIMARY KEY,
    source_obs_id        text NOT NULL,
    commodity_id         text NOT NULL REFERENCES commodity.instrument(commodity_id),
    market               text NOT NULL DEFAULT 'GLOBAL',
    grade                text NOT NULL DEFAULT 'STANDARD',
    quote_type           text NOT NULL DEFAULT 'SPOT' CHECK (quote_type IN ('SPOT', 'FUTURES_FRONT', 'INDEX', 'CONTRACT_REF')),
    price                numeric(14,4) NOT NULL,
    currency             char(3) NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
    unit                 text NOT NULL,
    normalized_price_gbp numeric(14,4),
    canonical_unit       text,
    fx_quote_id          uuid REFERENCES commodity.fx_quote(fx_quote_id),
    fx_rate_applied      numeric(14,6),
    conversion_method    text,
    effective_at         timestamptz NOT NULL,
    published_at         timestamptz NOT NULL,
    ingested_at          timestamptz NOT NULL,
    source_revision      integer NOT NULL DEFAULT 1 CHECK (source_revision >= 1),
    source_id            text NOT NULL,
    evidence_origin      text NOT NULL DEFAULT 'SYNTHETIC_FEED',
    status               text NOT NULL CHECK (status IN ('VALID', 'QUARANTINED', 'STALE')),
    quarantine_reasons   text[] NOT NULL DEFAULT '{}'::text[],
    content_fingerprint  text NOT NULL CHECK (content_fingerprint ~ '^[0-9a-f]{64}$'),
    created_at           timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_id, source_obs_id, source_revision)
);
CREATE INDEX IF NOT EXISTS ix_comm_quote_lookup
    ON commodity.market_quote (commodity_id, status, effective_at DESC, source_revision DESC);
CREATE INDEX IF NOT EXISTS ix_comm_quote_pit
    ON commodity.market_quote (commodity_id, published_at DESC, ingested_at DESC);

DROP TRIGGER IF EXISTS trg_comm_quote_append_only ON commodity.market_quote;
CREATE TRIGGER trg_comm_quote_append_only
    BEFORE UPDATE OR DELETE ON commodity.market_quote
    FOR EACH ROW EXECUTE FUNCTION commodity.forbid_change();

CREATE TABLE IF NOT EXISTS commodity.supplier_contract (
    contract_ref        text PRIMARY KEY CHECK (length(trim(contract_ref)) > 0),
    commodity_id        text NOT NULL REFERENCES commodity.instrument(commodity_id),
    supplier_name       text NOT NULL,
    hedged_fraction     numeric(5,4) NOT NULL DEFAULT 0 CHECK (hedged_fraction >= 0 AND hedged_fraction <= 1),
    fixed_price_fraction numeric(5,4) NOT NULL DEFAULT 0 CHECK (fixed_price_fraction >= 0 AND fixed_price_fraction <= 1),
    pass_through_cap    numeric(5,4) NOT NULL DEFAULT 1 CHECK (pass_through_cap >= 0 AND pass_through_cap <= 1),
    valid_from          date NOT NULL,
    valid_to            date,
    evidence_origin     text NOT NULL DEFAULT 'ASSUMPTION',
    created_at          timestamptz NOT NULL DEFAULT now(),
    CHECK (hedged_fraction + fixed_price_fraction <= 1),
    CHECK (valid_to IS NULL OR valid_to >= valid_from)
);

CREATE TABLE IF NOT EXISTS commodity.product_exposure (
    exposure_id          text PRIMARY KEY CHECK (length(trim(exposure_id)) > 0),
    sku                  text NOT NULL,
    commodity_id         text NOT NULL REFERENCES commodity.instrument(commodity_id),
    exposure_basis       text NOT NULL DEFAULT 'QUANTITY_BOM' CHECK (exposure_basis IN ('QUANTITY_BOM', 'SPEND_SHARE')),
    material_qty_per_unit numeric(14,6) NOT NULL CHECK (material_qty_per_unit >= 0),
    measurement_unit     text NOT NULL,
    yield_factor         numeric(6,4) NOT NULL DEFAULT 1.0 CHECK (yield_factor > 0 AND yield_factor <= 1),
    processing_loss_pct  numeric(6,3) NOT NULL DEFAULT 0.0 CHECK (processing_loss_pct >= 0 AND processing_loss_pct < 100),
    exposure_fraction    numeric(6,4) NOT NULL DEFAULT 1.0 CHECK (exposure_fraction >= 0 AND exposure_fraction <= 1),
    supplier_pass_through numeric(6,4) NOT NULL DEFAULT 0.5 CHECK (supplier_pass_through >= 0 AND supplier_pass_through <= 1),
    procurement_lag_days integer NOT NULL DEFAULT 0 CHECK (procurement_lag_days >= 0),
    hedged_fraction      numeric(6,4) NOT NULL DEFAULT 0.0 CHECK (hedged_fraction >= 0 AND hedged_fraction <= 1),
    fixed_price_fraction numeric(6,4) NOT NULL DEFAULT 0.0 CHECK (fixed_price_fraction >= 0 AND fixed_price_fraction <= 1),
    contract_ref         text REFERENCES commodity.supplier_contract(contract_ref),
    valid_from           date NOT NULL,
    valid_to             date,
    evidence_origin      text NOT NULL DEFAULT 'ASSUMPTION',
    assumption_status    text NOT NULL DEFAULT 'PROVISIONAL' CHECK (assumption_status IN ('PROVISIONAL', 'CALIBRATED', 'STAKEHOLDER_APPROVED')),
    created_at           timestamptz NOT NULL DEFAULT now(),
    CHECK (hedged_fraction + fixed_price_fraction <= 1),
    CHECK (valid_to IS NULL OR valid_to >= valid_from)
);
CREATE INDEX IF NOT EXISTS ix_comm_exp_sku ON commodity.product_exposure (sku, commodity_id, valid_from);

CREATE TABLE IF NOT EXISTS commodity.forecast_run (
    run_id            uuid PRIMARY KEY,
    commodity_id      text NOT NULL REFERENCES commodity.instrument(commodity_id),
    model_id          text NOT NULL,
    algorithm_version text NOT NULL,
    origin_date       date NOT NULL,
    horizon_days      integer NOT NULL CHECK (horizon_days >= 1),
    sample_size       integer NOT NULL CHECK (sample_size >= 0),
    mae_backtest      numeric(14,4),
    wape_backtest     numeric(10,4),
    baseline_wape_backtest numeric(10,4),
    fallback_used     boolean NOT NULL DEFAULT false,
    warnings          text[] NOT NULL DEFAULT '{}'::text[],
    created_at        timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS commodity.forecast_point (
    run_id          uuid NOT NULL REFERENCES commodity.forecast_run(run_id) ON DELETE CASCADE,
    step_day        integer NOT NULL CHECK (step_day >= 1),
    target_date     date NOT NULL,
    point_forecast  numeric(14,4) NOT NULL CHECK (point_forecast > 0),
    lower_bound     numeric(14,4),
    upper_bound     numeric(14,4),
    PRIMARY KEY (run_id, step_day)
);

CREATE TABLE IF NOT EXISTS commodity.cost_estimate (
    estimate_id                 uuid PRIMARY KEY,
    sku                         text NOT NULL,
    commodity_id                text NOT NULL REFERENCES commodity.instrument(commodity_id),
    world_version               text NOT NULL,
    scenario_id                 text NOT NULL DEFAULT 'baseline',
    as_of_date                  date NOT NULL,
    previous_unit_cost          numeric(14,4) NOT NULL CHECK (previous_unit_cost >= 0),
    projected_unit_cost         numeric(14,4) NOT NULL CHECK (projected_unit_cost >= 0),
    raw_material_saving_per_unit numeric(14,4) NOT NULL,
    effective_saving_per_unit   numeric(14,4) NOT NULL,
    cost_change_pct             numeric(10,4),
    earliest_applicable_date    date NOT NULL,
    supplier_pass_through       numeric(6,4) NOT NULL CHECK (supplier_pass_through >= 0 AND supplier_pass_through <= 1),
    cost_status                 text NOT NULL CHECK (cost_status IN ('ESTIMATE', 'INSUFFICIENT_EVIDENCE')),
    reason_codes                text[] NOT NULL DEFAULT '{}'::text[],
    evidence_fingerprint        text NOT NULL CHECK (evidence_fingerprint ~ '^[0-9a-f]{64}$'),
    created_at                  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_comm_cost_lookup
    ON commodity.cost_estimate (world_version, scenario_id, sku, as_of_date DESC);

CREATE TABLE IF NOT EXISTS commodity.agent_run (
    run_id                uuid PRIMARY KEY,
    agent_id              text NOT NULL DEFAULT 'commodity_intelligence_agent',
    agent_version         text NOT NULL,
    world_version         text NOT NULL,
    scenario_id           text NOT NULL DEFAULT 'baseline',
    business_date         date NOT NULL,
    status                text NOT NULL,
    recommendation_count  integer NOT NULL DEFAULT 0 CHECK (recommendation_count >= 0),
    policy_version        text NOT NULL,
    created_at            timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS commodity.recommendation (
    recommendation_id           uuid PRIMARY KEY,
    agent_run_id                uuid NOT NULL REFERENCES commodity.agent_run(run_id),
    agent_id                    text NOT NULL,
    agent_version               text NOT NULL,
    commodity_id                text NOT NULL REFERENCES commodity.instrument(commodity_id),
    sku                         text NOT NULL,
    world_version               text NOT NULL,
    scenario_id                 text NOT NULL DEFAULT 'baseline',
    business_date               date NOT NULL,
    knowledge_cutoff            timestamptz NOT NULL,
    source_quote_ids            uuid[] NOT NULL DEFAULT '{}'::uuid[],
    fx_quote_id                 uuid REFERENCES commodity.fx_quote(fx_quote_id),
    exposure_version            text NOT NULL,
    contract_version            text NOT NULL,
    policy_version              text NOT NULL,
    calculation_version         text NOT NULL,
    forecast_reference          text,
    current_unit_cost           numeric(14,4),
    estimated_future_unit_cost  numeric(14,4),
    potential_unit_saving       numeric(14,4),
    estimated_volume            integer,
    estimated_total_saving      numeric(14,2),
    effective_date              date,
    estimated_margin_impact     numeric(14,2),
    uncertainty                 text NOT NULL,
    recommended_action          text NOT NULL CHECK (recommended_action IN (
        'PROCUREMENT_PRICE_REVIEW', 'SUPPLIER_RENEGOTIATION_OPPORTUNITY',
        'POTENTIAL_MARGIN_EXPANSION', 'RETAIL_PRICE_REDUCTION_REVIEW',
        'COST_INCREASE_RISK', 'MARGIN_COMPRESSION_RISK',
        'MONITOR_MARKET', 'HOLD', 'INSUFFICIENT_EVIDENCE'
    )),
    alternative_actions         jsonb NOT NULL DEFAULT '[]'::jsonb,
    risk_classification         text NOT NULL,
    status                      text NOT NULL DEFAULT 'PENDING' CHECK (status IN (
        'PENDING', 'APPROVED', 'REJECTED', 'EXPIRED', 'SUPERSEDED', 'BLOCKED'
    )),
    execution_status            text NOT NULL DEFAULT 'DISABLED_NO_PROCUREMENT_OR_PRICE_EXECUTED'
        CHECK (execution_status = 'DISABLED_NO_PROCUREMENT_OR_PRICE_EXECUTED'),
    explanation                 text NOT NULL DEFAULT '',
    explanation_source          text NOT NULL DEFAULT 'template' CHECK (explanation_source IN ('template', 'llm')),
    evidence_quality            text NOT NULL CHECK (evidence_quality IN ('HIGH', 'MEDIUM', 'LOW', 'INSUFFICIENT')),
    reason_codes                text[] NOT NULL DEFAULT '{}'::text[],
    assumptions                 text[] NOT NULL DEFAULT '{}'::text[],
    assumption_sensitive        boolean NOT NULL DEFAULT false,
    escalation_required         boolean NOT NULL DEFAULT false,
    requires_human_approval     boolean NOT NULL DEFAULT true,
    estimation_flag             text NOT NULL DEFAULT 'ESTIMATE' CHECK (estimation_flag = 'ESTIMATE'),
    evidence_fingerprint        text NOT NULL CHECK (evidence_fingerprint ~ '^[0-9a-f]{64}$'),
    content_checksum            text NOT NULL CHECK (content_checksum ~ '^[0-9a-f]{64}$'),
    idempotency_key             text NOT NULL UNIQUE,
    expires_at                  timestamptz NOT NULL,
    created_at                  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_comm_intel_rec_lookup
    ON commodity.recommendation (world_version, scenario_id, status, business_date DESC);

CREATE TABLE IF NOT EXISTS commodity.approval (
    approval_id        uuid PRIMARY KEY,
    recommendation_id  uuid NOT NULL UNIQUE REFERENCES commodity.recommendation(recommendation_id),
    actor_id           text NOT NULL,
    actor_role         text NOT NULL,
    outcome            text NOT NULL CHECK (outcome IN ('APPROVED', 'REJECTED')),
    reason             text NOT NULL CHECK (char_length(trim(reason)) >= 3),
    shown_checksum     text NOT NULL CHECK (shown_checksum ~ '^[0-9a-f]{64}$'),
    risk_acknowledged  boolean NOT NULL DEFAULT false,
    execution_status   text NOT NULL DEFAULT 'DISABLED_NO_PROCUREMENT_OR_PRICE_EXECUTED'
        CHECK (execution_status = 'DISABLED_NO_PROCUREMENT_OR_PRICE_EXECUTED'),
    decided_at         timestamptz NOT NULL DEFAULT now()
);

-- Optional link on commercial.recommendation to store commodity_ref_id (forward-only)
ALTER TABLE commercial.recommendation
    ADD COLUMN IF NOT EXISTS commodity_ref_id uuid;
