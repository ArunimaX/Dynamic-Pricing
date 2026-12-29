-- Migration 028: Phase 5.1-R3B full immutable-row protection on promotion.recommendation
-- including cycle_id (023), is_fixture (027), and source_inputs_json (027), plus any future columns.
-- Forward-only. Never modifies historical migrations 001-027.

BEGIN;

CREATE OR REPLACE FUNCTION promotion.guard_recommendation_update()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'promotion.recommendation is append-only; DELETE is forbidden';
    END IF;
    IF OLD.status <> 'PENDING' AND NEW.status <> OLD.status THEN
        RAISE EXCEPTION 'cannot reverse terminal promotion recommendation status from % to %', OLD.status, NEW.status;
    END IF;
    -- Only status may change (PENDING -> APPROVED | REJECTED | SUPERSEDED).
    -- Comparing jsonb representations minus 'status' protects ALL columns
    -- including cycle_id, is_fixture, source_inputs_json, and any future columns.
    IF (to_jsonb(NEW) - 'status') IS DISTINCT FROM (to_jsonb(OLD) - 'status') THEN
        RAISE EXCEPTION 'immutable fields of promotion.recommendation cannot be modified';
    END IF;
    RETURN NEW;
END;
$$;

-- D05: Allow explicit 'derived_candidates_v0' version tag when caller omits pre-DB caller_intent_fingerprint.
ALTER TABLE promotion.portfolio_plan
    DROP CONSTRAINT IF EXISTS portfolio_plan_req_fp_ver_chk;

ALTER TABLE promotion.portfolio_plan
    ADD CONSTRAINT portfolio_plan_req_fp_ver_chk
    CHECK (request_fingerprint_version IN ('legacy_v0', 'caller_intent_v1', 'derived_candidates_v0'));

COMMIT;
