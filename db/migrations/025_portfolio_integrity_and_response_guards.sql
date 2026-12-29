-- Migration 025: Phase 5.1-R2 portfolio request_fingerprint constraints/immutability
-- and append-only guards for promotion.response_evidence.
-- Forward-only. Never modifies historical migrations 001-024.

BEGIN;

-- Explicit legacy marker for rows created prior to migration 025 (or backfilled by 024).
ALTER TABLE promotion.portfolio_plan
    ADD COLUMN IF NOT EXISTS request_fingerprint_legacy BOOLEAN NOT NULL DEFAULT FALSE;

UPDATE promotion.portfolio_plan
SET request_fingerprint = evidence_fingerprint,
    request_fingerprint_legacy = TRUE
WHERE request_fingerprint IS NULL;

ALTER TABLE promotion.portfolio_plan
    ALTER COLUMN request_fingerprint SET NOT NULL;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'portfolio_plan_req_fp_hex_chk'
          AND conrelid = 'promotion.portfolio_plan'::regclass
    ) THEN
        ALTER TABLE promotion.portfolio_plan
            ADD CONSTRAINT portfolio_plan_req_fp_hex_chk
            CHECK (request_fingerprint ~ '^[0-9a-f]{64}$');
    END IF;
END$$;

-- Protect immutable identity/fingerprint columns on promotion.portfolio_plan against UPDATE.
CREATE OR REPLACE FUNCTION promotion.guard_portfolio_plan_immutable_cols()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.request_fingerprint IS DISTINCT FROM OLD.request_fingerprint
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

DROP TRIGGER IF EXISTS trg_portfolio_plan_immutable_cols ON promotion.portfolio_plan;
CREATE TRIGGER trg_portfolio_plan_immutable_cols
    BEFORE UPDATE ON promotion.portfolio_plan
    FOR EACH ROW EXECUTE FUNCTION promotion.guard_portfolio_plan_immutable_cols();

-- Append-only guard on promotion.response_evidence (UPDATE/DELETE/TRUNCATE rejected).
CREATE OR REPLACE FUNCTION promotion.guard_response_evidence_append_only()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'promotion.response_evidence is append-only/immutable (% forbidden)', TG_OP
        USING ERRCODE = 'integrity_constraint_violation';
END;
$$;

DROP TRIGGER IF EXISTS trg_response_evidence_no_mod ON promotion.response_evidence;
CREATE TRIGGER trg_response_evidence_no_mod
    BEFORE UPDATE OR DELETE ON promotion.response_evidence
    FOR EACH ROW EXECUTE FUNCTION promotion.guard_response_evidence_append_only();

DROP TRIGGER IF EXISTS trg_response_evidence_no_truncate ON promotion.response_evidence;
CREATE TRIGGER trg_response_evidence_no_truncate
    BEFORE TRUNCATE ON promotion.response_evidence
    EXECUTE FUNCTION promotion.guard_response_evidence_append_only();

COMMIT;
