-- 018: Phase 3-R6 structured commercial evidence snapshot binding.
-- Forward-only additive migration; never modifies migrations 001 through 017.
-- Preserves all material evidence (forecast run/basis, per-store demands, transfer
-- plan lines, ETA revisions, lane versions, reconciliation, policy digest) alongside
-- commercial.recommendation for transactional approval revalidation and auditability.

ALTER TABLE commercial.recommendation
    ADD COLUMN IF NOT EXISTS evidence_snapshot jsonb NOT NULL DEFAULT '{}'::jsonb;
