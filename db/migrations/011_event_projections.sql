-- 011: Phase 2B Part II — Append-only reference consumer projection tables.
-- Forward-only migration; migrations 001 through 010 are untouched.
-- These tables are infrastructure reference read-models only (never live agent outputs).

CREATE TABLE IF NOT EXISTS events.recommendation_projection (
    projection_id          uuid PRIMARY KEY,
    event_id               uuid NOT NULL UNIQUE REFERENCES events.outbox(event_id),
    consumer_id            text NOT NULL CHECK (length(trim(consumer_id)) > 0),
    recommendation_id      uuid NOT NULL,
    sku                    text NOT NULL CHECK (length(trim(sku)) > 0),
    recommended_option     text NOT NULL CHECK (length(trim(recommended_option)) > 0),
    evidence_fingerprint   text NOT NULL CHECK (evidence_fingerprint ~ '^[0-9a-f]{64}$'),
    content_checksum       text NOT NULL CHECK (content_checksum ~ '^[0-9a-f]{64}$'),
    projected_at           timestamptz NOT NULL DEFAULT now(),
    UNIQUE (consumer_id, recommendation_id)
);

CREATE TRIGGER trg_events_rec_proj_append_only
    BEFORE UPDATE OR DELETE ON events.recommendation_projection
    FOR EACH ROW EXECUTE FUNCTION events.forbid_change();

CREATE TRIGGER trg_events_rec_proj_no_truncate
    BEFORE TRUNCATE ON events.recommendation_projection
    FOR EACH STATEMENT EXECUTE FUNCTION events.forbid_change();

CREATE TABLE IF NOT EXISTS events.inventory_evidence_projection (
    projection_id          uuid PRIMARY KEY,
    event_id               uuid NOT NULL UNIQUE REFERENCES events.outbox(event_id),
    consumer_id            text NOT NULL CHECK (length(trim(consumer_id)) > 0),
    event_type             text NOT NULL CHECK (length(trim(event_type)) > 0),
    source_entity_id       text NOT NULL CHECK (length(trim(source_entity_id)) > 0),
    sku                    text NOT NULL CHECK (length(trim(sku)) > 0),
    location_id            text NOT NULL CHECK (length(trim(location_id)) > 0),
    world_version          text,
    scenario_id            text NOT NULL CHECK (length(trim(scenario_id)) > 0),
    occurred_at            timestamptz NOT NULL,
    available_at           timestamptz NOT NULL,
    projected_at           timestamptz NOT NULL DEFAULT now()
);

CREATE TRIGGER trg_events_inv_proj_append_only
    BEFORE UPDATE OR DELETE ON events.inventory_evidence_projection
    FOR EACH ROW EXECUTE FUNCTION events.forbid_change();

CREATE TRIGGER trg_events_inv_proj_no_truncate
    BEFORE TRUNCATE ON events.inventory_evidence_projection
    FOR EACH STATEMENT EXECUTE FUNCTION events.forbid_change();
