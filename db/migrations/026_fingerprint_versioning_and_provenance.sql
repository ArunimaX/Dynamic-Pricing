-- Migration 026: Phase 5.1-R3A explicit fingerprint versioning and portfolio-line response provenance.
-- Forward-only. Never modifies historical migrations 001-025.

BEGIN;

-- Explicitly distinguish historical backfilled/024/025 rows ('legacy_v0') from
-- pre-DB caller-intent fingerprints ('caller_intent_v1').
-- Does NOT rewrite historical request_fingerprint values or invent caller intent.
ALTER TABLE promotion.portfolio_plan
    ADD COLUMN IF NOT EXISTS request_fingerprint_version TEXT NOT NULL DEFAULT 'legacy_v0';

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'portfolio_plan_req_fp_ver_chk'
          AND conrelid = 'promotion.portfolio_plan'::regclass
    ) THEN
        ALTER TABLE promotion.portfolio_plan
            ADD CONSTRAINT portfolio_plan_req_fp_ver_chk
            CHECK (request_fingerprint_version IN ('legacy_v0', 'caller_intent_v1'));
    END IF;
END$$;

-- Persist candidate-level response evidence provenance on portfolio_line (Section 5).
ALTER TABLE promotion.portfolio_line
    ADD COLUMN IF NOT EXISTS response_provenance JSONB;

-- Extend immutable identity/fingerprint column protection to request_fingerprint_version.
CREATE OR REPLACE FUNCTION promotion.guard_portfolio_plan_immutable_cols()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.request_fingerprint IS DISTINCT FROM OLD.request_fingerprint
       OR NEW.request_fingerprint_version IS DISTINCT FROM OLD.request_fingerprint_version
       OR NEW.evidence_fingerprint IS DISTINCT FROM OLD.evidence_fingerprint
       OR NEW.content_checksum IS DISTINCT FROM OLD.content_checksum
       OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
       OR NEW.request_fingerprint_legacy IS DISTINCT FROM OLD.request_fingerprint_legacy
    THEN
        RAISE EXCEPTION 'promotion.portfolio_plan identity/fingerprint columns are immutable (plan_id=%)', OLD.plan_id
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN NEW;
END;
$$;

COMMIT;
