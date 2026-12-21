-- 004: Phase 1E-A1 recommendation-scoped evidence fingerprints and stale-evidence lifecycle.
-- Forward-only migration; preserves all v1 and Phase 1E rows without mutating approved history.

ALTER TABLE recs.recommendation
    ADD COLUMN IF NOT EXISTS cycle_data_fingerprint              text,
    ADD COLUMN IF NOT EXISTS recommendation_evidence_fingerprint text,
    ADD COLUMN IF NOT EXISTS invalidated_at                      timestamptz,
    ADD COLUMN IF NOT EXISTS invalidation_reason                 text;

CREATE INDEX IF NOT EXISTS ix_rec_evidence_fp
    ON recs.recommendation (recommendation_evidence_fingerprint);
CREATE INDEX IF NOT EXISTS ix_rec_agent_status_asof
    ON recs.recommendation (agent, status, as_of_date);
