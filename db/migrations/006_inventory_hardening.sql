-- 006: Phase 2A-R forward hardening migration.
-- Adds cross-world validation to inventory.validate_reversal() and
-- inventory.validate_receipt_link() without editing applied migration 005.

CREATE OR REPLACE FUNCTION inventory.validate_reversal() RETURNS trigger AS $$
DECLARE
    orig inventory.stock_movement%ROWTYPE;
BEGIN
    IF NEW.movement_type = 'REVERSAL' THEN
        SELECT * INTO orig FROM inventory.stock_movement WHERE movement_id = NEW.reverses_movement_id;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'reversal target movement % not found', NEW.reverses_movement_id;
        END IF;
        IF orig.movement_type = 'REVERSAL' THEN
            RAISE EXCEPTION 'cannot reverse a REVERSAL movement (%)', orig.movement_id;
        END IF;
        IF orig.sku <> NEW.sku
           OR orig.location_id <> NEW.location_id
           OR orig.scenario_id <> NEW.scenario_id
           OR orig.world_version <> NEW.world_version THEN
            RAISE EXCEPTION 'reversal scope/world mismatch against target movement %', orig.movement_id;
        END IF;
        IF NEW.quantity <> -orig.quantity THEN
            RAISE EXCEPTION 'reversal quantity % must exactly negate target quantity %', NEW.quantity, orig.quantity;
        END IF;
        IF NEW.event_time < orig.event_time THEN
            RAISE EXCEPTION 'reversal event_time % cannot precede original event_time %', NEW.event_time, orig.event_time;
        END IF;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION inventory.validate_receipt_link() RETURNS trigger AS $$
DECLARE
    sh inventory.inbound_shipment%ROWTYPE;
    mv inventory.stock_movement%ROWTYPE;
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
    SELECT COALESCE(SUM(received_qty), 0) INTO linked_total
      FROM inventory.inbound_receipt_link WHERE shipment_id = NEW.shipment_id;
    IF linked_total + NEW.received_qty > sh.ordered_qty THEN
        RAISE EXCEPTION 'cumulative receipts % exceed ordered_qty % on shipment %',
            linked_total + NEW.received_qty, sh.ordered_qty, sh.shipment_id;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
