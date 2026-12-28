-- 015: Phase 2D-RP durable planning commitments for concurrent donor allocation safety.
-- Forward-only migration; never modifies migrations 001 through 014.
-- Planning commitments are DISTINCT from physical stock movements and reservations.

CREATE TABLE IF NOT EXISTS inventory.planning_commitment (
    commitment_id         uuid PRIMARY KEY,
    recommendation_id     uuid NOT NULL UNIQUE REFERENCES inventory.recommendation(recommendation_id),
    world_version         text NOT NULL,
    scenario_id           text NOT NULL DEFAULT 'baseline',
    sku                   text NOT NULL,
    source_location_id    text NOT NULL,
    destination_location_id text NOT NULL,
    committed_qty         integer NOT NULL CHECK (committed_qty > 0),
    status                text NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE', 'RELEASED', 'EXPIRED', 'CANCELLED')),
    created_at            timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_inv_commitment_donor_active
    ON inventory.planning_commitment (world_version, scenario_id, sku, source_location_id)
    WHERE status = 'ACTIVE';
