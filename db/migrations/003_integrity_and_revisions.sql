-- 003: Phase 1E decision integrity, immutable fingerprints, and durable revision conflicts.
-- Forward-only migration; preserves all v1 rows and never alters approved history in place.

ALTER TABLE recs.recommendation
    ADD COLUMN IF NOT EXISTS policy_sha256    text,
    ADD COLUMN IF NOT EXISTS data_fingerprint text,
    ADD COLUMN IF NOT EXISTS content_checksum text;

CREATE TABLE IF NOT EXISTS recs.revision_conflict (
    id                         uuid PRIMARY KEY,
    existing_recommendation_id uuid NOT NULL REFERENCES recs.recommendation(id),
    cycle_id                   uuid NOT NULL,
    agent                      text NOT NULL,
    action_type                text NOT NULL,
    scope_key                  text NOT NULL,
    sku                        text NOT NULL,
    as_of_date                 date NOT NULL,
    existing_fingerprint       text,
    incoming_fingerprint       text NOT NULL,
    existing_status            text NOT NULL,
    conflict_reason            text NOT NULL,
    incoming_payload           jsonb NOT NULL,
    status                     text NOT NULL DEFAULT 'OPEN'
                                   CHECK (status IN ('OPEN', 'RESOLVED')),
    detected_at                timestamptz NOT NULL DEFAULT now(),
    UNIQUE (existing_recommendation_id, incoming_fingerprint)
);

CREATE INDEX IF NOT EXISTS ix_revision_conflict_sku_status
    ON recs.revision_conflict (sku, status);
CREATE INDEX IF NOT EXISTS ix_revision_conflict_existing_rec
    ON recs.revision_conflict (existing_recommendation_id, status);
