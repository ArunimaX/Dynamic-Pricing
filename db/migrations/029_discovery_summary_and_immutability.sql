-- Migration 029: Phase 5.1-R3B.1 immutable discovery summary on promotion.portfolio_plan
-- for exact initial-vs-replay response parity without rebuilding mutable evidence (R3B-D04).
-- Forward-only. Never modifies historical migrations 001-028.

BEGIN;

ALTER TABLE promotion.portfolio_plan
    ADD COLUMN IF NOT EXISTS discovery_summary_json JSONB;

CREATE OR REPLACE FUNCTION promotion.guard_portfolio_plan_immutable_cols()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.request_fingerprint IS DISTINCT FROM OLD.request_fingerprint
       OR NEW.request_fingerprint_version IS DISTINCT FROM OLD.request_fingerprint_version
       OR NEW.evidence_fingerprint IS DISTINCT FROM OLD.evidence_fingerprint
       OR NEW.content_checksum IS DISTINCT FROM OLD.content_checksum
       OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
       OR NEW.request_fingerprint_legacy IS DISTINCT FROM OLD.request_fingerprint_legacy
       OR NEW.discovery_summary_json IS DISTINCT FROM OLD.discovery_summary_json
    THEN
        RAISE EXCEPTION 'promotion.portfolio_plan identity/fingerprint columns are immutable (plan_id=%)', OLD.plan_id
            USING ERRCODE = 'integrity_constraint_violation';
    END IF;
    RETURN NEW;
END;
$$;

COMMIT;
