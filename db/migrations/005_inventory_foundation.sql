-- 005: Phase 2A Inventory Data Architecture, Append-Only Stock Movement Ledger,
-- Reservations, Inbound Shipments (with ETA Revisions & Receipt Links),
-- Immutable Inventory Snapshots, and Reconciliation Records.
--
-- Forward-only additive migration. Never modifies migrations 001 through 004.
-- Preserves all existing recommendations, approvals, conflicts, and audit rows.
-- Rules: quantities are integer units, money is NUMERIC (never float), timestamps
-- are UTC timestamptz, and every row carries source, world_version, and scenario_id.

CREATE SCHEMA IF NOT EXISTS inventory;

CREATE OR REPLACE FUNCTION inventory.forbid_change() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION '%.% is append-only/immutable (% not allowed)', TG_TABLE_SCHEMA, TG_TABLE_NAME, TG_OP;
END;
$$ LANGUAGE plpgsql;

-- ---------------------------------------------------------------------------
-- A. INVENTORY LOCATIONS (stores link directly to core.store without duplication)
-- ---------------------------------------------------------------------------
CREATE TABLE inventory.location (
    location_id    text PRIMARY KEY CHECK (length(trim(location_id)) > 0),
    name           text NOT NULL CHECK (length(trim(name)) > 0),
    location_type  text NOT NULL CHECK (location_type IN ('STORE', 'WAREHOUSE', 'DISTRIBUTION_CENTRE')),
    region         text NOT NULL CHECK (length(trim(region)) > 0),
    store_id       text UNIQUE REFERENCES core.store(store_id),
    is_active      boolean NOT NULL DEFAULT true,
    source         text NOT NULL CHECK (length(trim(source)) > 0),
    world_version  text NOT NULL CHECK (length(trim(world_version)) > 0),
    scenario_id    text NOT NULL DEFAULT 'baseline' CHECK (length(trim(scenario_id)) > 0),
    created_at     timestamptz NOT NULL DEFAULT now(),
    CHECK ((location_type = 'STORE') = (store_id IS NOT NULL))
);

CREATE INDEX ix_inv_location_type_region ON inventory.location (location_type, region);
CREATE INDEX ix_inv_location_scenario ON inventory.location (scenario_id);

-- ---------------------------------------------------------------------------
-- B. TRANSFER LANES (synthetic assumptions explicitly labelled)
-- ---------------------------------------------------------------------------
CREATE TABLE inventory.transfer_lane (
    lane_id                  text PRIMARY KEY CHECK (length(trim(lane_id)) > 0),
    origin_location_id       text NOT NULL REFERENCES inventory.location(location_id),
    destination_location_id  text NOT NULL REFERENCES inventory.location(location_id),
    lead_time_days           integer NOT NULL CHECK (lead_time_days >= 0),
    max_capacity_units       integer CHECK (max_capacity_units IS NULL OR max_capacity_units > 0),
    case_pack_units          integer NOT NULL DEFAULT 1 CHECK (case_pack_units > 0),
    unit_transfer_cost       numeric(12,4) NOT NULL DEFAULT 0 CHECK (unit_transfer_cost >= 0),
    currency                 char(3) NOT NULL DEFAULT 'GBP' CHECK (currency ~ '^[A-Z]{3}$'),
    is_active                boolean NOT NULL DEFAULT true,
    is_assumption            boolean NOT NULL DEFAULT true,
    assumption_note          text,
    source                   text NOT NULL CHECK (length(trim(source)) > 0),
    world_version            text NOT NULL CHECK (length(trim(world_version)) > 0),
    scenario_id              text NOT NULL DEFAULT 'baseline' CHECK (length(trim(scenario_id)) > 0),
    created_at               timestamptz NOT NULL DEFAULT now(),
    CHECK (origin_location_id <> destination_location_id),
    UNIQUE (origin_location_id, destination_location_id, scenario_id)
);

-- ---------------------------------------------------------------------------
-- C. STOCK MOVEMENT LEDGER (append-only, idempotent, signed, reversible)
-- ---------------------------------------------------------------------------
CREATE TABLE inventory.stock_movement (
    movement_id           uuid PRIMARY KEY,
    idempotency_key       text NOT NULL UNIQUE CHECK (length(trim(idempotency_key)) > 0),
    sku                   text NOT NULL REFERENCES core.product(sku),
    location_id           text NOT NULL REFERENCES inventory.location(location_id),
    business_date         date NOT NULL,
    event_time            timestamptz NOT NULL,
    available_at          timestamptz NOT NULL,
    movement_type         text NOT NULL CHECK (movement_type IN (
                              'OPENING_BALANCE',
                              'SUPPLIER_RECEIPT',
                              'SALE',
                              'TRANSFER_OUT',
                              'TRANSFER_IN',
                              'RETURN',
                              'WASTE',
                              'SHRINKAGE',
                              'ADJUSTMENT',
                              'REVERSAL'
                          )),
    quantity              integer NOT NULL,
    source_ref            text NOT NULL CHECK (length(trim(source_ref)) > 0),
    evidence_origin       text NOT NULL CHECK (evidence_origin IN ('OBSERVED', 'INFERRED', 'SCENARIO_FIXTURE')),
    transfer_ref          text CHECK (transfer_ref IS NULL OR length(trim(transfer_ref)) > 0),
    reverses_movement_id  uuid UNIQUE REFERENCES inventory.stock_movement(movement_id),
    note                  text,
    source_system         text NOT NULL CHECK (length(trim(source_system)) > 0),
    world_version         text NOT NULL CHECK (length(trim(world_version)) > 0),
    scenario_id           text NOT NULL DEFAULT 'baseline' CHECK (length(trim(scenario_id)) > 0),
    created_at            timestamptz NOT NULL DEFAULT now(),
    CHECK (available_at >= event_time),
    CHECK (
        (movement_type = 'OPENING_BALANCE' AND quantity >= 0)
        OR (movement_type IN ('SUPPLIER_RECEIPT', 'TRANSFER_IN', 'RETURN') AND quantity > 0)
        OR (movement_type IN ('SALE', 'TRANSFER_OUT', 'WASTE', 'SHRINKAGE') AND quantity < 0)
        OR (movement_type IN ('ADJUSTMENT', 'REVERSAL') AND quantity <> 0)
    ),
    CHECK ((movement_type = 'REVERSAL') = (reverses_movement_id IS NOT NULL)),
    CHECK ((movement_type IN ('TRANSFER_OUT', 'TRANSFER_IN')) = (transfer_ref IS NOT NULL))
);

CREATE INDEX ix_inv_mv_lookup
    ON inventory.stock_movement (scenario_id, sku, location_id, business_date, event_time, movement_id);
CREATE INDEX ix_inv_mv_pit
    ON inventory.stock_movement (scenario_id, sku, location_id, available_at);
CREATE INDEX ix_inv_mv_transfer
    ON inventory.stock_movement (scenario_id, transfer_ref)
    WHERE transfer_ref IS NOT NULL;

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
        IF orig.sku <> NEW.sku OR orig.location_id <> NEW.location_id OR orig.scenario_id <> NEW.scenario_id THEN
            RAISE EXCEPTION 'reversal scope mismatch against target movement %', orig.movement_id;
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

CREATE TRIGGER trg_inv_mv_validate_reversal
    BEFORE INSERT ON inventory.stock_movement
    FOR EACH ROW EXECUTE FUNCTION inventory.validate_reversal();

CREATE TRIGGER trg_inv_mv_append_only
    BEFORE UPDATE OR DELETE ON inventory.stock_movement
    FOR EACH ROW EXECUTE FUNCTION inventory.forbid_change();

CREATE TRIGGER trg_inv_mv_no_truncate
    BEFORE TRUNCATE ON inventory.stock_movement
    FOR EACH STATEMENT EXECUTE FUNCTION inventory.forbid_change();

-- ---------------------------------------------------------------------------
-- D. STOCK RESERVATIONS (lifecycle-enforced, point-in-time reconstructable)
-- ---------------------------------------------------------------------------
CREATE TABLE inventory.reservation (
    reservation_id         uuid PRIMARY KEY,
    idempotency_key        text NOT NULL UNIQUE CHECK (length(trim(idempotency_key)) > 0),
    sku                    text NOT NULL REFERENCES core.product(sku),
    location_id            text NOT NULL REFERENCES inventory.location(location_id),
    quantity               integer NOT NULL CHECK (quantity > 0),
    created_at             timestamptz NOT NULL,
    available_at           timestamptz NOT NULL,
    expires_at             timestamptz,
    released_at            timestamptz,
    released_available_at  timestamptz,
    consumed_at            timestamptz,
    consumed_available_at  timestamptz,
    purpose                text NOT NULL CHECK (length(trim(purpose)) > 0),
    source_ref             text NOT NULL CHECK (length(trim(source_ref)) > 0),
    status                 text NOT NULL CHECK (status IN ('ACTIVE', 'EXPIRED', 'RELEASED', 'CONSUMED')),
    source_system          text NOT NULL CHECK (length(trim(source_system)) > 0),
    world_version          text NOT NULL CHECK (length(trim(world_version)) > 0),
    scenario_id            text NOT NULL DEFAULT 'baseline' CHECK (length(trim(scenario_id)) > 0),
    recorded_at            timestamptz NOT NULL DEFAULT now(),
    CHECK (available_at >= created_at),
    CHECK (expires_at IS NULL OR expires_at > created_at),
    CHECK (NOT (released_at IS NOT NULL AND consumed_at IS NOT NULL)),
    CHECK ((status = 'RELEASED') = (released_at IS NOT NULL)),
    CHECK ((status = 'CONSUMED') = (consumed_at IS NOT NULL)),
    CHECK (status <> 'EXPIRED' OR expires_at IS NOT NULL),
    CHECK (released_at IS NULL OR (released_at >= created_at AND released_available_at IS NOT NULL AND released_available_at >= released_at)),
    CHECK (consumed_at IS NULL OR (consumed_at >= created_at AND consumed_available_at IS NOT NULL AND consumed_available_at >= consumed_at))
);

CREATE INDEX ix_inv_res_lookup
    ON inventory.reservation (scenario_id, sku, location_id, status, available_at);

CREATE OR REPLACE FUNCTION inventory.validate_reservation_transition() RETURNS trigger AS $$
BEGIN
    IF OLD.reservation_id <> NEW.reservation_id
       OR OLD.idempotency_key <> NEW.idempotency_key
       OR OLD.sku <> NEW.sku
       OR OLD.location_id <> NEW.location_id
       OR OLD.quantity <> NEW.quantity
       OR OLD.created_at <> NEW.created_at
       OR OLD.available_at <> NEW.available_at
       OR OLD.scenario_id <> NEW.scenario_id THEN
        RAISE EXCEPTION 'immutable reservation identity/quantity fields cannot be modified';
    END IF;
    IF OLD.status <> 'ACTIVE' AND NEW.status <> OLD.status THEN
        RAISE EXCEPTION 'invalid reservation transition from terminal state % to %', OLD.status, NEW.status;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER trg_inv_res_transition
    BEFORE UPDATE ON inventory.reservation
    FOR EACH ROW EXECUTE FUNCTION inventory.validate_reservation_transition();

CREATE TRIGGER trg_inv_res_no_delete
    BEFORE DELETE ON inventory.reservation
    FOR EACH ROW EXECUTE FUNCTION inventory.forbid_change();

CREATE TRIGGER trg_inv_res_no_truncate
    BEFORE TRUNCATE ON inventory.reservation
    FOR EACH STATEMENT EXECUTE FUNCTION inventory.forbid_change();

-- ---------------------------------------------------------------------------
-- E. INBOUND SHIPMENTS, APPEND-ONLY ETA REVISIONS, AND RECEIPT LINKS
-- ---------------------------------------------------------------------------
CREATE TABLE inventory.inbound_shipment (
    shipment_id              uuid PRIMARY KEY,
    idempotency_key          text NOT NULL UNIQUE CHECK (length(trim(idempotency_key)) > 0),
    sku                      text NOT NULL REFERENCES core.product(sku),
    destination_location_id  text NOT NULL REFERENCES inventory.location(location_id),
    origin_location_id       text REFERENCES inventory.location(location_id),
    ordered_qty              integer NOT NULL CHECK (ordered_qty > 0),
    expected_qty             integer NOT NULL CHECK (expected_qty >= 0 AND expected_qty <= ordered_qty),
    received_qty             integer NOT NULL DEFAULT 0 CHECK (received_qty >= 0 AND received_qty <= ordered_qty),
    ordered_at               timestamptz NOT NULL,
    expected_arrival         timestamptz NOT NULL,
    actual_arrival           timestamptz,
    available_at             timestamptz NOT NULL,
    status                   text NOT NULL CHECK (status IN (
                                 'ORDERED', 'CONFIRMED', 'IN_TRANSIT', 'DELAYED',
                                 'PARTIALLY_RECEIVED', 'RECEIVED', 'CANCELLED'
                             )),
    source_ref               text NOT NULL CHECK (length(trim(source_ref)) > 0),
    source_system            text NOT NULL CHECK (length(trim(source_system)) > 0),
    world_version            text NOT NULL CHECK (length(trim(world_version)) > 0),
    scenario_id              text NOT NULL DEFAULT 'baseline' CHECK (length(trim(scenario_id)) > 0),
    recorded_at              timestamptz NOT NULL DEFAULT now(),
    CHECK (origin_location_id IS NULL OR origin_location_id <> destination_location_id),
    CHECK (available_at >= ordered_at),
    CHECK (expected_arrival >= ordered_at),
    CHECK (actual_arrival IS NULL OR actual_arrival >= ordered_at),
    CHECK (status <> 'RECEIVED' OR (received_qty > 0 AND actual_arrival IS NOT NULL)),
    CHECK (status <> 'PARTIALLY_RECEIVED' OR (received_qty > 0 AND received_qty < expected_qty))
);

CREATE INDEX ix_inv_inb_lookup
    ON inventory.inbound_shipment (scenario_id, sku, destination_location_id, status, expected_arrival);

CREATE TRIGGER trg_inv_inb_no_truncate
    BEFORE TRUNCATE ON inventory.inbound_shipment
    FOR EACH STATEMENT EXECUTE FUNCTION inventory.forbid_change();

CREATE TABLE inventory.inbound_eta_revision (
    revision_id       uuid PRIMARY KEY,
    shipment_id       uuid NOT NULL REFERENCES inventory.inbound_shipment(shipment_id),
    expected_arrival  timestamptz NOT NULL,
    expected_qty      integer NOT NULL CHECK (expected_qty >= 0),
    received_qty      integer NOT NULL DEFAULT 0 CHECK (received_qty >= 0),
    status            text NOT NULL CHECK (status IN (
                          'ORDERED', 'CONFIRMED', 'IN_TRANSIT', 'DELAYED',
                          'PARTIALLY_RECEIVED', 'RECEIVED', 'CANCELLED'
                      )),
    effective_at      timestamptz NOT NULL,
    available_at      timestamptz NOT NULL,
    reason            text,
    source_ref        text NOT NULL CHECK (length(trim(source_ref)) > 0),
    created_at        timestamptz NOT NULL DEFAULT now(),
    CHECK (available_at >= effective_at)
);

CREATE INDEX ix_inv_eta_rev_shipment_pit
    ON inventory.inbound_eta_revision (shipment_id, available_at, effective_at, revision_id);

CREATE TRIGGER trg_inv_eta_rev_append_only
    BEFORE UPDATE OR DELETE ON inventory.inbound_eta_revision
    FOR EACH ROW EXECUTE FUNCTION inventory.forbid_change();

CREATE TRIGGER trg_inv_eta_rev_no_truncate
    BEFORE TRUNCATE ON inventory.inbound_eta_revision
    FOR EACH STATEMENT EXECUTE FUNCTION inventory.forbid_change();

CREATE TABLE inventory.inbound_receipt_link (
    shipment_id   uuid NOT NULL REFERENCES inventory.inbound_shipment(shipment_id),
    movement_id   uuid NOT NULL UNIQUE REFERENCES inventory.stock_movement(movement_id),
    received_qty  integer NOT NULL CHECK (received_qty > 0),
    created_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (shipment_id, movement_id)
);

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
    IF mv.sku <> sh.sku OR mv.location_id <> sh.destination_location_id OR mv.scenario_id <> sh.scenario_id THEN
        RAISE EXCEPTION 'receipt link scope mismatch between shipment % and movement %', sh.shipment_id, mv.movement_id;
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

CREATE TRIGGER trg_inv_rcpt_validate
    BEFORE INSERT ON inventory.inbound_receipt_link
    FOR EACH ROW EXECUTE FUNCTION inventory.validate_receipt_link();

CREATE TRIGGER trg_inv_rcpt_append_only
    BEFORE UPDATE OR DELETE ON inventory.inbound_receipt_link
    FOR EACH ROW EXECUTE FUNCTION inventory.forbid_change();

CREATE TRIGGER trg_inv_rcpt_no_truncate
    BEFORE TRUNCATE ON inventory.inbound_receipt_link
    FOR EACH STATEMENT EXECUTE FUNCTION inventory.forbid_change();

-- ---------------------------------------------------------------------------
-- F. IMMUTABLE INVENTORY SNAPSHOTS
-- ---------------------------------------------------------------------------
CREATE TABLE inventory.snapshot (
    snapshot_id                   uuid PRIMARY KEY,
    sku                           text NOT NULL REFERENCES core.product(sku),
    location_id                   text NOT NULL REFERENCES inventory.location(location_id),
    scenario_id                   text NOT NULL DEFAULT 'baseline' CHECK (length(trim(scenario_id)) > 0),
    business_cutoff               timestamptz NOT NULL,
    knowledge_cutoff              timestamptz NOT NULL,
    physical_stock                integer NOT NULL,
    reserved_stock                integer NOT NULL CHECK (reserved_stock >= 0),
    unavailable_stock             integer NOT NULL CHECK (unavailable_stock >= 0),
    safety_stock                  integer NOT NULL DEFAULT 0 CHECK (safety_stock >= 0),
    in_transit_out_qty            integer NOT NULL DEFAULT 0 CHECK (in_transit_out_qty >= 0),
    in_transit_in_qty             integer NOT NULL DEFAULT 0 CHECK (in_transit_in_qty >= 0),
    raw_atp                       integer NOT NULL,
    usable_atp                    integer NOT NULL CHECK (usable_atp >= 0),
    commercially_available        integer NOT NULL CHECK (commercially_available >= 0),
    confirmed_inbound_by_horizon  jsonb NOT NULL DEFAULT '{}'::jsonb,
    data_quality_status           text NOT NULL CHECK (data_quality_status IN ('OK', 'WARNING', 'QUARANTINED', 'RECONCILIATION_ERROR')),
    quality_issues                jsonb NOT NULL DEFAULT '[]'::jsonb,
    evidence_fingerprint          text NOT NULL CHECK (evidence_fingerprint ~ '^[0-9a-f]{64}$'),
    calculation_version           text NOT NULL CHECK (length(trim(calculation_version)) > 0),
    source_system                 text NOT NULL CHECK (length(trim(source_system)) > 0),
    world_version                 text NOT NULL CHECK (length(trim(world_version)) > 0),
    created_at                    timestamptz NOT NULL DEFAULT now(),
    CHECK (raw_atp = physical_stock - reserved_stock - unavailable_stock),
    CHECK (usable_atp = GREATEST(0, raw_atp)),
    CHECK (commercially_available = GREATEST(0, usable_atp - safety_stock)),
    UNIQUE (sku, location_id, scenario_id, business_cutoff, knowledge_cutoff, evidence_fingerprint, calculation_version)
);

CREATE INDEX ix_inv_snap_lookup
    ON inventory.snapshot (scenario_id, sku, location_id, business_cutoff, knowledge_cutoff);
CREATE INDEX ix_inv_snap_fp
    ON inventory.snapshot (evidence_fingerprint);

CREATE TRIGGER trg_inv_snap_immutable
    BEFORE UPDATE OR DELETE ON inventory.snapshot
    FOR EACH ROW EXECUTE FUNCTION inventory.forbid_change();

CREATE TRIGGER trg_inv_snap_no_truncate
    BEFORE TRUNCATE ON inventory.snapshot
    FOR EACH STATEMENT EXECUTE FUNCTION inventory.forbid_change();

-- ---------------------------------------------------------------------------
-- G. IMMUTABLE RECONCILIATION RESULTS
-- ---------------------------------------------------------------------------
CREATE TABLE inventory.reconciliation (
    reconciliation_id     uuid PRIMARY KEY,
    sku                   text NOT NULL REFERENCES core.product(sku),
    location_id           text NOT NULL REFERENCES inventory.location(location_id),
    scenario_id           text NOT NULL DEFAULT 'baseline' CHECK (length(trim(scenario_id)) > 0),
    business_date         date NOT NULL,
    knowledge_cutoff      timestamptz NOT NULL,
    expected_stock        integer NOT NULL,
    observed_stock        integer NOT NULL,
    difference            integer NOT NULL,
    status                text NOT NULL CHECK (status IN ('MATCHED', 'DISCREPANCY', 'MISSING_OBSERVATION', 'UNKNOWN_OPENING')),
    reason                text NOT NULL CHECK (length(trim(reason)) > 0),
    evidence_fingerprint  text NOT NULL CHECK (evidence_fingerprint ~ '^[0-9a-f]{64}$'),
    world_version         text NOT NULL CHECK (length(trim(world_version)) > 0),
    created_at            timestamptz NOT NULL DEFAULT now(),
    CHECK (difference = observed_stock - expected_stock),
    UNIQUE (sku, location_id, scenario_id, business_date, knowledge_cutoff, evidence_fingerprint)
);

CREATE INDEX ix_inv_recon_lookup
    ON inventory.reconciliation (scenario_id, sku, location_id, business_date, status);

CREATE TRIGGER trg_inv_recon_immutable
    BEFORE UPDATE OR DELETE ON inventory.reconciliation
    FOR EACH ROW EXECUTE FUNCTION inventory.forbid_change();

CREATE TRIGGER trg_inv_recon_no_truncate
    BEFORE TRUNCATE ON inventory.reconciliation
    FOR EACH STATEMENT EXECUTE FUNCTION inventory.forbid_change();
