-- 007: Phase 2A-A1 temporal integrity hardening (forward-only; 001-006 untouched).
-- NOTE: The future Phase 2B transactional event outbox must use migration 008+.
--
-- 1. Mark immutable initial shipment state rows in inventory.inbound_eta_revision
--    so bitemporal reconstruction never falls back to a mutable shipment summary row.
-- 2. Lock immutable reservation metadata and previously recorded terminal transition
--    timestamps inside inventory.validate_reservation_transition().

ALTER TABLE inventory.inbound_eta_revision
    ADD COLUMN IF NOT EXISTS is_initial boolean NOT NULL DEFAULT false;

CREATE UNIQUE INDEX IF NOT EXISTS ix_inv_eta_rev_one_initial
    ON inventory.inbound_eta_revision (shipment_id)
    WHERE is_initial = true;

CREATE OR REPLACE FUNCTION inventory.validate_reservation_transition() RETURNS trigger AS $$
BEGIN
    IF OLD.reservation_id <> NEW.reservation_id
       OR OLD.idempotency_key <> NEW.idempotency_key
       OR OLD.sku <> NEW.sku
       OR OLD.location_id <> NEW.location_id
       OR OLD.quantity <> NEW.quantity
       OR OLD.created_at <> NEW.created_at
       OR OLD.available_at <> NEW.available_at
       OR OLD.scenario_id <> NEW.scenario_id
       OR OLD.world_version <> NEW.world_version
       OR OLD.source_ref <> NEW.source_ref
       OR OLD.source_system <> NEW.source_system
       OR OLD.purpose <> NEW.purpose
       OR OLD.expires_at IS DISTINCT FROM NEW.expires_at THEN
        RAISE EXCEPTION 'immutable reservation identity/metadata fields cannot be modified';
    END IF;
    IF (OLD.released_at IS NOT NULL AND OLD.released_at IS DISTINCT FROM NEW.released_at)
       OR (OLD.released_available_at IS NOT NULL AND OLD.released_available_at IS DISTINCT FROM NEW.released_available_at)
       OR (OLD.consumed_at IS NOT NULL AND OLD.consumed_at IS DISTINCT FROM NEW.consumed_at)
       OR (OLD.consumed_available_at IS NOT NULL AND OLD.consumed_available_at IS DISTINCT FROM NEW.consumed_available_at) THEN
        RAISE EXCEPTION 'previously recorded reservation terminal timestamps cannot be rewritten';
    END IF;
    IF OLD.status <> 'ACTIVE' AND NEW.status <> OLD.status THEN
        RAISE EXCEPTION 'invalid reservation transition from terminal state % to %', OLD.status, NEW.status;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
