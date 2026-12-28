-- 012: Phase 2B-A1 — World-version isolation for aggregate version uniqueness & ordering.
-- Forward-only migration; migrations 001 through 011 are untouched.
--
-- Migration 010 indexed (aggregate_type, aggregate_id, scenario_id, aggregate_version),
-- omitting world_version so W1 and W2 could collide or block each other.
-- Uses COALESCE(world_version, '') so NULL-world events remain strictly duplicate-checked
-- while W1 and W2 coexist independently.

DROP INDEX IF EXISTS events.ix_events_outbox_agg_version;

CREATE UNIQUE INDEX ix_events_outbox_agg_version
    ON events.outbox (aggregate_type, aggregate_id, COALESCE(world_version, ''), scenario_id, aggregate_version)
    WHERE aggregate_version IS NOT NULL;

CREATE INDEX IF NOT EXISTS ix_events_outbox_agg_world_ver
    ON events.outbox (aggregate_type, aggregate_id, COALESCE(world_version, ''), scenario_id, aggregate_version)
    WHERE aggregate_version IS NOT NULL;
