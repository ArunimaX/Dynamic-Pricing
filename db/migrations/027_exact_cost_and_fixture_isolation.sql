-- Migration 027: Phase 5.1-R3A.1 exact 4-decimal financial source inputs
-- and persistent fixture isolation on promotion.recommendation.
-- Forward-only. Never modifies historical migrations 001-026.

BEGIN;

-- Persistent unambiguous marker preventing synthetic fixture recommendations
-- from ever becoming operationally approvable (even if matching DB rows appear later).
ALTER TABLE promotion.recommendation
    ADD COLUMN IF NOT EXISTS is_fixture BOOLEAN NOT NULL DEFAULT FALSE;

-- Exact 4-decimal authoritative source inputs (regular_price, promo_price, unit_cost,
-- currency, selected funding terms) captured at recommendation creation time so
-- approval-time revalidation never compares against 2-decimal display-rounded fields.
ALTER TABLE promotion.recommendation
    ADD COLUMN IF NOT EXISTS source_inputs_json JSONB;

COMMIT;
