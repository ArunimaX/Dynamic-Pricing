-- Migration 031: UC4 Phase 5.1-R3B.3 world-scoped store membership serialization (OBS-01).
-- Forward-only. Never modifies historical migrations 001-030.
--
-- Protects ALL-store promotion inventory coverage calculation against concurrent
-- core.store INSERT / UPDATE / DELETE (including world_version changes) without
-- globally serializing unrelated worlds:
--   pg_advisory_xact_lock(hashtextextended('store_world:' || world_version, 0))
--
-- Lock order across promotion planning & approval:
--   1. promo_cat:{world_version}:{scenario_id}:{category}
--   2. national_price_sku:{sku} (sorted ascending)
--   3. store_world:{world_version} (when store_scope = 'ALL')
--   4. promotion.planning_cycle FOR UPDATE
--   5. promotion.recommendation FOR UPDATE
--   6. promotion.budget_reservation FOR UPDATE
--
-- Rollback (manual, forward-only env only):
--   DROP TRIGGER IF EXISTS trg_lock_store_world_scope ON core.store;
--   DROP FUNCTION IF EXISTS promotion.tg_lock_store_world_scope();
--   DROP FUNCTION IF EXISTS promotion.lock_store_world(TEXT);

BEGIN;

CREATE OR REPLACE FUNCTION promotion.lock_store_world(p_world_version TEXT)
RETURNS VOID LANGUAGE plpgsql AS $$
BEGIN
    IF p_world_version IS NOT NULL AND btrim(p_world_version) <> '' THEN
        PERFORM pg_advisory_xact_lock(hashtextextended('store_world:' || p_world_version, 0));
    END IF;
END;
$$;

CREATE OR REPLACE FUNCTION promotion.tg_lock_store_world_scope()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
DECLARE
    v_old_wv TEXT := NULL;
    v_new_wv TEXT := NULL;
    v_first  TEXT;
    v_second TEXT;
BEGIN
    IF TG_OP IN ('UPDATE', 'DELETE') THEN
        v_old_wv := OLD.world_version;
    END IF;
    IF TG_OP IN ('INSERT', 'UPDATE') THEN
        v_new_wv := NEW.world_version;
    END IF;

    IF v_old_wv IS NOT NULL AND v_new_wv IS NOT NULL AND v_old_wv <> v_new_wv THEN
        IF v_old_wv < v_new_wv THEN
            v_first := v_old_wv;
            v_second := v_new_wv;
        ELSE
            v_first := v_new_wv;
            v_second := v_old_wv;
        END IF;
        PERFORM promotion.lock_store_world(v_first);
        PERFORM promotion.lock_store_world(v_second);
    ELSE
        PERFORM promotion.lock_store_world(COALESCE(v_new_wv, v_old_wv));
    END IF;

    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_lock_store_world_scope ON core.store;
CREATE TRIGGER trg_lock_store_world_scope
    BEFORE INSERT OR UPDATE OR DELETE ON core.store
    FOR EACH ROW EXECUTE FUNCTION promotion.tg_lock_store_world_scope();

COMMIT;
