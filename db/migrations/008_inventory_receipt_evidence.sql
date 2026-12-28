-- 008: Phase 2A-A2 explicit receipt-link to ETA revision evidence binding.
-- Forward-only migration; migrations 001 through 007 are untouched.
-- NOTE: The future Phase 2B transactional event outbox must use migration 009+.

ALTER TABLE inventory.inbound_receipt_link
    ADD COLUMN IF NOT EXISTS eta_revision_id uuid
        REFERENCES inventory.inbound_eta_revision(revision_id);

CREATE UNIQUE INDEX IF NOT EXISTS ix_inv_rcpt_link_eta_rev
    ON inventory.inbound_receipt_link (eta_revision_id)
    WHERE eta_revision_id IS NOT NULL;

CREATE OR REPLACE FUNCTION inventory.validate_receipt_link() RETURNS trigger AS $$
DECLARE
    sh inventory.inbound_shipment%ROWTYPE;
    mv inventory.stock_movement%ROWTYPE;
    rv inventory.inbound_eta_revision%ROWTYPE;
    linked_total integer;
BEGIN
    SELECT * INTO sh FROM inventory.inbound_shipment WHERE shipment_id = NEW.shipment_id FOR UPDATE;
    SELECT * INTO mv FROM inventory.stock_movement WHERE movement_id = NEW.movement_id;
    IF sh.status = 'CANCELLED' THEN
        RAISE EXCEPTION 'cannot link receipt to CANCELLED shipment %', sh.shipment_id;
    END IF;
    IF mv.movement_type NOT IN ('SUPPLIER_RECEIPT', 'TRANSFER_IN') THEN
        RAISE EXCEPTION 'receipt link movement % must be SUPPLIER_RECEIPT or TRANSFER_IN, got %', mv.movement_id, mv.movement_type;
    END IF;
    IF mv.sku <> sh.sku
       OR mv.location_id <> sh.destination_location_id
       OR mv.scenario_id <> sh.scenario_id
       OR mv.world_version <> sh.world_version THEN
        RAISE EXCEPTION 'receipt link scope/world mismatch between shipment % and movement %', sh.shipment_id, mv.movement_id;
    END IF;
    IF mv.quantity <> NEW.received_qty THEN
        RAISE EXCEPTION 'receipt link qty % must match movement qty %', NEW.received_qty, mv.quantity;
    END IF;
    IF NEW.eta_revision_id IS NOT NULL THEN
        SELECT * INTO rv FROM inventory.inbound_eta_revision WHERE revision_id = NEW.eta_revision_id;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'receipt link eta_revision_id % not found', NEW.eta_revision_id;
        END IF;
        IF rv.shipment_id <> NEW.shipment_id THEN
            RAISE EXCEPTION 'receipt link eta_revision_id % belongs to shipment %, not %',
                NEW.eta_revision_id, rv.shipment_id, NEW.shipment_id;
        END IF;
    END IF;
    SELECT COALESCE(SUM(received_qty), 0) INTO linked_total
      FROM inventory.inbound_receipt_link WHERE shipment_id = NEW.shipment_id;
    IF linked_total + NEW.received_qty > sh.ordered_qty THEN
        RAISE EXCEPTION 'cumulative receipts % exceed ordered_qty % on shipment %',
            linked_total + NEW.received_qty, sh.ordered_qty, sh.shipment_id;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
