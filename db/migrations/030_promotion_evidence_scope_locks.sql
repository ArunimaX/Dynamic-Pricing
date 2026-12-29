-- Migration 030: UC4 Phase 5.1-R3B.2V3-B1 database-enforced promotion evidence scope serialization.
-- Forward-only. Never modifies historical migrations 001-029.
--
-- Acquires the exact same transaction-scoped per-SKU advisory lock used by
-- infra/inventory_store.py:lock_skus(conn, [sku]):
--   pg_advisory_xact_lock(hashtextextended('national_price_sku:' || sku, 0))
-- on BEFORE INSERT / UPDATE / DELETE of every authoritative evidence table read
-- during promotion approval validation. Covers direct raw SQL writers as well as
-- application writers and phantom-row INSERTs without serializing unrelated SKUs.
--
-- Deterministic lock ordering:
--   When a single row UPDATE changes sku (OLD.sku <> NEW.sku), both scopes are
--   acquired in ascending lexicographical order.
--
-- Rollback (manual, forward-only env only):
--   DROP TRIGGER IF EXISTS ... ON each table below;
--   DROP FUNCTION IF EXISTS promotion.tg_lock_budget_reservation_scope();
--   DROP FUNCTION IF EXISTS promotion.tg_lock_evidence_sku_scope();
--   DROP FUNCTION IF EXISTS promotion.lock_evidence_sku(TEXT);

BEGIN;

CREATE OR REPLACE FUNCTION promotion.lock_evidence_sku(p_sku TEXT)
RETURNS VOID LANGUAGE plpgsql AS $$
BEGIN
    IF p_sku IS NOT NULL AND btrim(p_sku) <> '' THEN
        PERFORM pg_advisory_xact_lock(hashtextextended('national_price_sku:' || p_sku, 0));
    END IF;
END;
$$;

CREATE OR REPLACE FUNCTION promotion.tg_lock_evidence_sku_scope()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
DECLARE
    v_old_sku TEXT := NULL;
    v_new_sku TEXT := NULL;
    v_first   TEXT;
    v_second  TEXT;
BEGIN
    IF TG_OP IN ('UPDATE', 'DELETE') THEN
        v_old_sku := OLD.sku;
    END IF;
    IF TG_OP IN ('INSERT', 'UPDATE') THEN
        v_new_sku := NEW.sku;
    END IF;

    IF v_old_sku IS NOT NULL AND v_new_sku IS NOT NULL AND v_old_sku <> v_new_sku THEN
        IF v_old_sku < v_new_sku THEN
            v_first := v_old_sku;
            v_second := v_new_sku;
        ELSE
            v_first := v_new_sku;
            v_second := v_old_sku;
        END IF;
        PERFORM promotion.lock_evidence_sku(v_first);
        PERFORM promotion.lock_evidence_sku(v_second);
    ELSE
        PERFORM promotion.lock_evidence_sku(COALESCE(v_new_sku, v_old_sku));
    END IF;

    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END;
$$;

CREATE OR REPLACE FUNCTION promotion.tg_lock_budget_reservation_scope()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
DECLARE
    v_old_sku TEXT := NULL;
    v_new_sku TEXT := NULL;
    v_first   TEXT;
    v_second  TEXT;
BEGIN
    IF TG_OP IN ('UPDATE', 'DELETE') THEN
        SELECT r.sku INTO v_old_sku
        FROM promotion.recommendation r
        WHERE r.recommendation_id = OLD.recommendation_id;
    END IF;
    IF TG_OP IN ('INSERT', 'UPDATE') THEN
        SELECT r.sku INTO v_new_sku
        FROM promotion.recommendation r
        WHERE r.recommendation_id = NEW.recommendation_id;
    END IF;

    IF v_old_sku IS NOT NULL AND v_new_sku IS NOT NULL AND v_old_sku <> v_new_sku THEN
        IF v_old_sku < v_new_sku THEN
            v_first := v_old_sku;
            v_second := v_new_sku;
        ELSE
            v_first := v_new_sku;
            v_second := v_old_sku;
        END IF;
        PERFORM promotion.lock_evidence_sku(v_first);
        PERFORM promotion.lock_evidence_sku(v_second);
    ELSE
        PERFORM promotion.lock_evidence_sku(COALESCE(v_new_sku, v_old_sku));
    END IF;

    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_lock_evidence_sku_core_product ON core.product;
CREATE TRIGGER trg_lock_evidence_sku_core_product
    BEFORE INSERT OR UPDATE OR DELETE ON core.product
    FOR EACH ROW EXECUTE FUNCTION promotion.tg_lock_evidence_sku_scope();

DROP TRIGGER IF EXISTS trg_lock_evidence_sku_our_price ON facts.our_price;
CREATE TRIGGER trg_lock_evidence_sku_our_price
    BEFORE INSERT OR UPDATE OR DELETE ON facts.our_price
    FOR EACH ROW EXECUTE FUNCTION promotion.tg_lock_evidence_sku_scope();

DROP TRIGGER IF EXISTS trg_lock_evidence_sku_stock_snapshot ON facts.stock_snapshot;
CREATE TRIGGER trg_lock_evidence_sku_stock_snapshot
    BEFORE INSERT OR UPDATE OR DELETE ON facts.stock_snapshot
    FOR EACH ROW EXECUTE FUNCTION promotion.tg_lock_evidence_sku_scope();

DROP TRIGGER IF EXISTS trg_lock_evidence_sku_stock_movement ON inventory.stock_movement;
CREATE TRIGGER trg_lock_evidence_sku_stock_movement
    BEFORE INSERT OR UPDATE OR DELETE ON inventory.stock_movement
    FOR EACH ROW EXECUTE FUNCTION promotion.tg_lock_evidence_sku_scope();

DROP TRIGGER IF EXISTS trg_lock_evidence_sku_reservation ON inventory.reservation;
CREATE TRIGGER trg_lock_evidence_sku_reservation
    BEFORE INSERT OR UPDATE OR DELETE ON inventory.reservation
    FOR EACH ROW EXECUTE FUNCTION promotion.tg_lock_evidence_sku_scope();

DROP TRIGGER IF EXISTS trg_lock_evidence_sku_planning_commitment ON inventory.planning_commitment;
CREATE TRIGGER trg_lock_evidence_sku_planning_commitment
    BEFORE INSERT OR UPDATE OR DELETE ON inventory.planning_commitment
    FOR EACH ROW EXECUTE FUNCTION promotion.tg_lock_evidence_sku_scope();

DROP TRIGGER IF EXISTS trg_lock_evidence_sku_snapshot ON inventory.snapshot;
CREATE TRIGGER trg_lock_evidence_sku_snapshot
    BEFORE INSERT OR UPDATE OR DELETE ON inventory.snapshot
    FOR EACH ROW EXECUTE FUNCTION promotion.tg_lock_evidence_sku_scope();

DROP TRIGGER IF EXISTS trg_lock_evidence_sku_funding_term ON promotion.funding_term;
CREATE TRIGGER trg_lock_evidence_sku_funding_term
    BEFORE INSERT OR UPDATE OR DELETE ON promotion.funding_term
    FOR EACH ROW EXECUTE FUNCTION promotion.tg_lock_evidence_sku_scope();

DROP TRIGGER IF EXISTS trg_lock_evidence_sku_budget_reservation ON promotion.budget_reservation;
CREATE TRIGGER trg_lock_evidence_sku_budget_reservation
    BEFORE INSERT OR UPDATE OR DELETE ON promotion.budget_reservation
    FOR EACH ROW EXECUTE FUNCTION promotion.tg_lock_budget_reservation_scope();

COMMIT;
