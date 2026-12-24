-- 013: Phase 2C forecasting, inventory risk & replenishment intelligence schema.
-- Forward-only migration; never modifies migrations 001 through 012.
-- Operational tables NEVER store synthetic hidden latent ground truth.

CREATE SCHEMA IF NOT EXISTS forecasting;

CREATE TABLE IF NOT EXISTS forecasting.model_version (
    model_id              text NOT NULL,
    algorithm_version     text NOT NULL,
    feature_profile       text,
    feature_spec_version  text NOT NULL,
    training_world        text NOT NULL,
    training_cutoff       date,
    training_fingerprint  text NOT NULL CHECK (training_fingerprint ~ '^[0-9a-f]{64}$'),
    target_type           text NOT NULL,
    lifecycle_state       text NOT NULL CHECK (lifecycle_state IN ('CANDIDATE', 'CHAMPION', 'FALLBACK', 'RETIRED')),
    parameters            jsonb NOT NULL DEFAULT '{}'::jsonb,
    metrics               jsonb NOT NULL DEFAULT '{}'::jsonb,
    selection_rationale   text NOT NULL DEFAULT '',
    seed                  integer NOT NULL DEFAULT 42,
    created_at            timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (model_id, algorithm_version, training_fingerprint)
);

CREATE TABLE IF NOT EXISTS forecasting.forecast_run (
    run_id                uuid PRIMARY KEY,
    world_version         text NOT NULL,
    scenario_id           text NOT NULL DEFAULT 'baseline',
    origin_date           date NOT NULL,
    knowledge_cutoff      timestamptz NOT NULL,
    model_id              text NOT NULL,
    algorithm_version     text NOT NULL,
    target_type           text NOT NULL,
    horizon_days          integer NOT NULL CHECK (horizon_days >= 1),
    feature_fingerprint   text NOT NULL CHECK (feature_fingerprint ~ '^[0-9a-f]{64}$'),
    evidence_fingerprint  text NOT NULL CHECK (evidence_fingerprint ~ '^[0-9a-f]{64}$'),
    policy_version        text NOT NULL,
    calculation_version   text NOT NULL,
    status                text NOT NULL,
    idempotency_key       text NOT NULL UNIQUE,
    row_count             integer NOT NULL CHECK (row_count >= 0),
    created_at            timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_forecast_run_lookup
    ON forecasting.forecast_run (world_version, scenario_id, origin_date DESC);

CREATE TABLE IF NOT EXISTS forecasting.daily_forecast (
    forecast_id           uuid PRIMARY KEY,
    run_id                uuid NOT NULL REFERENCES forecasting.forecast_run(run_id),
    world_version         text NOT NULL,
    scenario_id           text NOT NULL DEFAULT 'baseline',
    sku                   text NOT NULL,
    store_id              text NOT NULL,
    origin_date           date NOT NULL,
    horizon_step          integer NOT NULL CHECK (horizon_step >= 1),
    target_date           date NOT NULL,
    point_forecast        numeric(14,4) NOT NULL CHECK (point_forecast >= 0),
    p10                   numeric(14,4) CHECK (p10 IS NULL OR p10 >= 0),
    p25                   numeric(14,4) CHECK (p25 IS NULL OR p25 >= 0),
    p50                   numeric(14,4) CHECK (p50 IS NULL OR p50 >= 0),
    p75                   numeric(14,4) CHECK (p75 IS NULL OR p75 >= 0),
    p90                   numeric(14,4) CHECK (p90 IS NULL OR p90 >= 0),
    p95                   numeric(14,4) CHECK (p95 IS NULL OR p95 >= 0),
    calibration_scope     text,
    calibration_samples   integer CHECK (calibration_samples IS NULL OR calibration_samples >= 0),
    model_id              text NOT NULL,
    algorithm_version     text NOT NULL,
    status                text NOT NULL,
    estimation_flag       text NOT NULL DEFAULT 'ESTIMATE' CHECK (estimation_flag = 'ESTIMATE'),
    reason_codes          text[] NOT NULL DEFAULT '{}'::text[],
    created_at            timestamptz NOT NULL DEFAULT now(),
    CHECK (target_date = origin_date + horizon_step),
    CHECK (
        p10 IS NULL OR p25 IS NULL OR p50 IS NULL OR p75 IS NULL OR p90 IS NULL OR p95 IS NULL
        OR (p10 <= p25 AND p25 <= p50 AND p50 <= p75 AND p75 <= p90 AND p90 <= p95)
    ),
    UNIQUE (run_id, sku, store_id, horizon_step)
);

CREATE INDEX IF NOT EXISTS ix_daily_forecast_sku_date
    ON forecasting.daily_forecast (world_version, scenario_id, sku, store_id, target_date);

CREATE TABLE IF NOT EXISTS forecasting.inventory_risk_assessment (
    risk_id                              uuid PRIMARY KEY,
    world_version                        text NOT NULL,
    scenario_id                          text NOT NULL DEFAULT 'baseline',
    sku                                  text NOT NULL,
    location_id                          text NOT NULL,
    origin_date                          date NOT NULL,
    review_horizon_days                  integer NOT NULL CHECK (review_horizon_days >= 1),
    lead_time_days                       integer NOT NULL CHECK (lead_time_days >= 1),
    opening_physical_stock               integer NOT NULL,
    opening_active_reservations          integer NOT NULL CHECK (opening_active_reservations >= 0),
    opening_raw_atp                      integer NOT NULL,
    inbound_included_qty                 integer NOT NULL CHECK (inbound_included_qty >= 0),
    inbound_excluded_delayed_qty         integer NOT NULL CHECK (inbound_excluded_delayed_qty >= 0),
    stockout_prob_before_replenishment   numeric(6,4) NOT NULL CHECK (stockout_prob_before_replenishment BETWEEN 0 AND 1),
    stockout_prob_in_horizon             numeric(6,4) NOT NULL CHECK (stockout_prob_in_horizon BETWEEN 0 AND 1),
    shortage_prob_horizon_end            numeric(6,4) NOT NULL CHECK (shortage_prob_horizon_end BETWEEN 0 AND 1),
    expected_lost_units                  numeric(14,4) NOT NULL CHECK (expected_lost_units >= 0),
    expected_shortage_days               numeric(10,4) NOT NULL CHECK (expected_shortage_days >= 0),
    earliest_stockout_date               date,
    expected_fill_rate                   numeric(6,4) CHECK (expected_fill_rate IS NULL OR expected_fill_rate BETWEEN 0 AND 1),
    expected_ending_inventory            numeric(14,4) NOT NULL,
    overstock_prob                       numeric(6,4) NOT NULL CHECK (overstock_prob BETWEEN 0 AND 1),
    expected_excess_units                numeric(14,4) NOT NULL CHECK (expected_excess_units >= 0),
    days_of_supply                       numeric(10,2),
    projected_carrying_cost              numeric(14,2),
    risk_classification                  text NOT NULL,
    overstock_classification             text NOT NULL,
    status                               text NOT NULL,
    estimation_flag                      text NOT NULL DEFAULT 'ESTIMATE' CHECK (estimation_flag = 'ESTIMATE'),
    policy_version                       text NOT NULL,
    calculation_version                  text NOT NULL,
    evidence_fingerprint                 text NOT NULL CHECK (evidence_fingerprint ~ '^[0-9a-f]{64}$'),
    reason_codes                         text[] NOT NULL DEFAULT '{}'::text[],
    created_at                           timestamptz NOT NULL DEFAULT now(),
    UNIQUE (world_version, scenario_id, sku, location_id, origin_date, review_horizon_days, evidence_fingerprint)
);

CREATE TABLE IF NOT EXISTS forecasting.replenishment_estimate (
    estimate_id                          uuid PRIMARY KEY,
    world_version                        text NOT NULL,
    scenario_id                          text NOT NULL DEFAULT 'baseline',
    sku                                  text NOT NULL,
    location_id                          text NOT NULL,
    origin_date                          date NOT NULL,
    lead_time_days                       integer NOT NULL CHECK (lead_time_days >= 1),
    review_period_days                   integer NOT NULL CHECK (review_period_days >= 0),
    target_cycle_service_level           numeric(6,4) NOT NULL CHECK (target_cycle_service_level > 0 AND target_cycle_service_level < 1),
    expected_lead_time_demand            numeric(14,4) NOT NULL CHECK (expected_lead_time_demand >= 0),
    safety_stock_units                   numeric(14,4) NOT NULL CHECK (safety_stock_units >= 0),
    safety_stock_method                  text NOT NULL,
    reorder_point_units                  numeric(14,4) NOT NULL CHECK (reorder_point_units >= 0),
    order_up_to_level                    numeric(14,4) NOT NULL CHECK (order_up_to_level >= 0),
    inventory_position                   integer NOT NULL,
    preliminary_required_qty             integer NOT NULL CHECK (preliminary_required_qty >= 0),
    recommended_order_qty                integer NOT NULL CHECK (recommended_order_qty >= 0),
    remaining_shortage_qty               integer NOT NULL CHECK (remaining_shortage_qty >= 0),
    case_pack_qty                        integer NOT NULL CHECK (case_pack_qty >= 1),
    moq_qty                              integer NOT NULL CHECK (moq_qty >= 0),
    max_order_qty                        integer CHECK (max_order_qty IS NULL OR max_order_qty >= 0),
    feasible                             boolean NOT NULL,
    acquisition_cost                     numeric(14,2),
    carrying_cost_estimate               numeric(14,2),
    shortage_cost_estimate               numeric(14,2),
    lost_margin_exposure                 numeric(14,2),
    net_commercial_impact                numeric(14,2),
    financial_status                     text NOT NULL,
    status                               text NOT NULL,
    estimation_flag                      text NOT NULL DEFAULT 'ESTIMATE' CHECK (estimation_flag = 'ESTIMATE'),
    policy_version                       text NOT NULL,
    calculation_version                  text NOT NULL,
    evidence_fingerprint                 text NOT NULL CHECK (evidence_fingerprint ~ '^[0-9a-f]{64}$'),
    reason_codes                         text[] NOT NULL DEFAULT '{}'::text[],
    created_at                           timestamptz NOT NULL DEFAULT now(),
    UNIQUE (world_version, scenario_id, sku, location_id, origin_date, lead_time_days, evidence_fingerprint)
);
