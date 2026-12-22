-- 010: Phase 2B Part I — Transactional Event Outbox, Subscriptions, Deliveries,
-- Consumer Receipts, Append-Only Attempt History, and Admin Requeue Audit.
-- Forward-only migration; migrations 001 through 009 are untouched.

CREATE SCHEMA IF NOT EXISTS events;

CREATE OR REPLACE FUNCTION events.forbid_change() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION '%.% is append-only/immutable (% not allowed)', TG_TABLE_SCHEMA, TG_TABLE_NAME, TG_OP;
END;
$$ LANGUAGE plpgsql;

-- ---------------------------------------------------------------------------
-- A. IMMUTABLE EVENT OUTBOX
-- ---------------------------------------------------------------------------
CREATE TABLE events.outbox (
    event_id              uuid PRIMARY KEY,
    event_type            text NOT NULL CHECK (length(trim(event_type)) > 0),
    schema_version        text NOT NULL CHECK (length(trim(schema_version)) > 0),
    producer              text NOT NULL CHECK (length(trim(producer)) > 0),
    aggregate_type        text NOT NULL CHECK (length(trim(aggregate_type)) > 0),
    aggregate_id          text NOT NULL CHECK (length(trim(aggregate_id)) > 0),
    aggregate_version     integer CHECK (aggregate_version IS NULL OR aggregate_version >= 1),
    occurred_at           timestamptz NOT NULL,
    available_at          timestamptz NOT NULL,
    recorded_at           timestamptz NOT NULL DEFAULT now(),
    correlation_id        uuid NOT NULL,
    causation_id          uuid REFERENCES events.outbox(event_id),
    idempotency_key       text NOT NULL CHECK (length(trim(idempotency_key)) > 0),
    world_version         text CHECK (world_version IS NULL OR length(trim(world_version)) > 0),
    scenario_id           text NOT NULL DEFAULT 'baseline' CHECK (length(trim(scenario_id)) > 0),
    scope_key             text NOT NULL CHECK (length(trim(scope_key)) > 0),
    payload               jsonb NOT NULL,
    payload_fingerprint   text NOT NULL CHECK (payload_fingerprint ~ '^[0-9a-f]{64}$'),
    evidence_fingerprint  text CHECK (evidence_fingerprint IS NULL OR evidence_fingerprint ~ '^[0-9a-f]{64}$'),
    CHECK (available_at >= occurred_at),
    UNIQUE (producer, idempotency_key)
);

CREATE UNIQUE INDEX ix_events_outbox_agg_version
    ON events.outbox (aggregate_type, aggregate_id, scenario_id, aggregate_version)
    WHERE aggregate_version IS NOT NULL;

CREATE INDEX ix_events_outbox_agg_history
    ON events.outbox (aggregate_type, aggregate_id, scenario_id, occurred_at, event_id);

CREATE INDEX ix_events_outbox_correlation
    ON events.outbox (correlation_id, recorded_at);

CREATE TRIGGER trg_events_outbox_append_only
    BEFORE UPDATE OR DELETE ON events.outbox
    FOR EACH ROW EXECUTE FUNCTION events.forbid_change();

CREATE TRIGGER trg_events_outbox_no_truncate
    BEFORE TRUNCATE ON events.outbox
    FOR EACH STATEMENT EXECUTE FUNCTION events.forbid_change();

-- ---------------------------------------------------------------------------
-- B. SUBSCRIPTIONS (effective from activation_at; no retroactive replay by default)
-- ---------------------------------------------------------------------------
CREATE TABLE events.subscription (
    subscription_id  uuid PRIMARY KEY,
    consumer_id      text NOT NULL CHECK (length(trim(consumer_id)) > 0),
    event_type       text NOT NULL CHECK (length(trim(event_type)) > 0),
    schema_version   text NOT NULL CHECK (length(trim(schema_version)) > 0),
    is_active        boolean NOT NULL DEFAULT true,
    activated_at     timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    description      text,
    UNIQUE (consumer_id, event_type, schema_version)
);

CREATE INDEX ix_events_sub_active_lookup
    ON events.subscription (event_type, schema_version)
    WHERE is_active = true;

-- ---------------------------------------------------------------------------
-- C. PER-CONSUMER DELIVERY STATE (at-least-once with lease fencing)
-- ---------------------------------------------------------------------------
CREATE TABLE events.delivery (
    delivery_id         uuid PRIMARY KEY,
    event_id            uuid NOT NULL REFERENCES events.outbox(event_id),
    consumer_id         text NOT NULL CHECK (length(trim(consumer_id)) > 0),
    consumer_version    text NOT NULL DEFAULT '1.0.0' CHECK (length(trim(consumer_version)) > 0),
    status              text NOT NULL DEFAULT 'PENDING' CHECK (status IN (
                            'PENDING', 'PROCESSING', 'RETRY_WAIT', 'SUCCEEDED', 'DEAD_LETTER'
                        )),
    attempt_count       integer NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    next_attempt_at     timestamptz NOT NULL DEFAULT now(),
    lease_owner         text,
    lease_token         uuid,
    lease_generation    integer NOT NULL DEFAULT 0 CHECK (lease_generation >= 0),
    lease_expires_at    timestamptz,
    created_at          timestamptz NOT NULL DEFAULT now(),
    completed_at        timestamptz,
    last_error_code     text,
    last_error_summary  text,
    UNIQUE (event_id, consumer_id),
    CHECK ((status = 'SUCCEEDED') = (completed_at IS NOT NULL)),
    CHECK (
        status <> 'PROCESSING'
        OR (lease_owner IS NOT NULL AND lease_token IS NOT NULL AND lease_expires_at IS NOT NULL AND lease_generation >= 1)
    )
);

CREATE INDEX ix_events_delivery_due
    ON events.delivery (next_attempt_at, created_at, delivery_id)
    WHERE status IN ('PENDING', 'RETRY_WAIT');

CREATE INDEX ix_events_delivery_expired_lease
    ON events.delivery (lease_expires_at, delivery_id)
    WHERE status = 'PROCESSING';

CREATE INDEX ix_events_delivery_consumer_status
    ON events.delivery (consumer_id, status, next_attempt_at);

CREATE INDEX ix_events_delivery_dead_letter
    ON events.delivery (created_at, delivery_id)
    WHERE status = 'DEAD_LETTER';

-- ---------------------------------------------------------------------------
-- D. IMMUTABLE CONSUMER RECEIPTS (deduplication across ordinary version upgrades)
-- ---------------------------------------------------------------------------
CREATE TABLE events.consumer_receipt (
    receipt_id        uuid PRIMARY KEY,
    consumer_id       text NOT NULL CHECK (length(trim(consumer_id)) > 0),
    event_id          uuid NOT NULL REFERENCES events.outbox(event_id),
    delivery_id       uuid NOT NULL REFERENCES events.delivery(delivery_id),
    consumer_version  text NOT NULL CHECK (length(trim(consumer_version)) > 0),
    effect_ref        text CHECK (effect_ref IS NULL OR length(trim(effect_ref)) > 0),
    processed_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (consumer_id, event_id)
);

CREATE TRIGGER trg_events_receipt_append_only
    BEFORE UPDATE OR DELETE ON events.consumer_receipt
    FOR EACH ROW EXECUTE FUNCTION events.forbid_change();

CREATE TRIGGER trg_events_receipt_no_truncate
    BEFORE TRUNCATE ON events.consumer_receipt
    FOR EACH STATEMENT EXECUTE FUNCTION events.forbid_change();

-- ---------------------------------------------------------------------------
-- E. APPEND-ONLY DELIVERY ATTEMPT AUDIT
-- ---------------------------------------------------------------------------
CREATE TABLE events.delivery_attempt (
    attempt_id        uuid PRIMARY KEY,
    delivery_id       uuid NOT NULL REFERENCES events.delivery(delivery_id),
    event_id          uuid NOT NULL REFERENCES events.outbox(event_id),
    consumer_id       text NOT NULL CHECK (length(trim(consumer_id)) > 0),
    attempt_number    integer NOT NULL CHECK (attempt_number >= 1),
    worker_id         text NOT NULL CHECK (length(trim(worker_id)) > 0),
    lease_generation  integer NOT NULL CHECK (lease_generation >= 1),
    attempted_at      timestamptz NOT NULL DEFAULT now(),
    outcome           text NOT NULL CHECK (outcome IN (
                          'CLAIMED', 'SUCCEEDED', 'RETRY_SCHEDULED', 'DEAD_LETTERED', 'LEASE_RECOVERED', 'STALE_REJECTED'
                      )),
    error_category    text,
    error_summary     text,
    retryable         boolean NOT NULL DEFAULT false
);

CREATE INDEX ix_events_attempt_delivery
    ON events.delivery_attempt (delivery_id, attempted_at);

CREATE TRIGGER trg_events_attempt_append_only
    BEFORE UPDATE OR DELETE ON events.delivery_attempt
    FOR EACH ROW EXECUTE FUNCTION events.forbid_change();

CREATE TRIGGER trg_events_attempt_no_truncate
    BEFORE TRUNCATE ON events.delivery_attempt
    FOR EACH STATEMENT EXECUTE FUNCTION events.forbid_change();

-- ---------------------------------------------------------------------------
-- F. APPEND-ONLY ADMINISTRATIVE REQUEUE LOG
-- ---------------------------------------------------------------------------
CREATE TABLE events.admin_requeue_log (
    requeue_id        uuid PRIMARY KEY,
    delivery_id       uuid NOT NULL REFERENCES events.delivery(delivery_id),
    event_id          uuid NOT NULL REFERENCES events.outbox(event_id),
    consumer_id       text NOT NULL CHECK (length(trim(consumer_id)) > 0),
    operator_id       text NOT NULL CHECK (length(trim(operator_id)) > 0),
    previous_status   text NOT NULL CHECK (previous_status = 'DEAD_LETTER'),
    reason            text NOT NULL CHECK (length(trim(reason)) >= 3),
    requeued_at       timestamptz NOT NULL DEFAULT now()
);

CREATE TRIGGER trg_events_requeue_append_only
    BEFORE UPDATE OR DELETE ON events.admin_requeue_log
    FOR EACH ROW EXECUTE FUNCTION events.forbid_change();

CREATE TRIGGER trg_events_requeue_no_truncate
    BEFORE TRUNCATE ON events.admin_requeue_log
    FOR EACH STATEMENT EXECUTE FUNCTION events.forbid_change();
