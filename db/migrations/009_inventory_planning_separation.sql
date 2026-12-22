-- 009: Phase 2A-BV authoritative planning vs receipt revision separation.
-- Forward-only migration; migrations 001 through 008 are untouched.
-- NOTE: The future Phase 2B transactional event outbox must use migration 010+.
--
-- Adds explicit `revision_kind` ('PLANNING' | 'RECEIPT') on inventory.inbound_eta_revision
-- so receipt-generated records can never overwrite planning ETA, expected_qty, DELAYED,
-- or CANCELLED states, without parsing free-text reason strings.

ALTER TABLE inventory.inbound_eta_revision
    ADD COLUMN IF NOT EXISTS revision_kind text NOT NULL DEFAULT 'PLANNING'
        CHECK (revision_kind IN ('PLANNING', 'RECEIPT'));

-- Backfill existing receipt-linked revisions deterministically from inbound_receipt_link FK
UPDATE inventory.inbound_eta_revision r
SET revision_kind = 'RECEIPT'
FROM inventory.inbound_receipt_link l
WHERE l.eta_revision_id = r.revision_id
  AND r.revision_kind <> 'RECEIPT';

CREATE INDEX IF NOT EXISTS ix_inv_eta_rev_planning_pit
    ON inventory.inbound_eta_revision (shipment_id, revision_kind, available_at, effective_at, revision_id);
