-- Phase 5-R2: Full row immutability for promotion.recommendation & decision integrity
-- Forward-only migration; never edits migrations 001..021.

CREATE OR REPLACE FUNCTION promotion.guard_recommendation_update()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'promotion.recommendation is append-only; DELETE is forbidden';
    END IF;
    IF OLD.status <> 'PENDING' AND NEW.status <> OLD.status THEN
        RAISE EXCEPTION 'cannot reverse terminal promotion recommendation status from % to %', OLD.status, NEW.status;
    END IF;
    -- Only status may change (PENDING -> APPROVED | REJECTED | SUPERSEDED). All other columns immutable.
    IF NEW.recommendation_id IS DISTINCT FROM OLD.recommendation_id
       OR NEW.run_id IS DISTINCT FROM OLD.run_id
       OR NEW.world_version IS DISTINCT FROM OLD.world_version
       OR NEW.scenario_id IS DISTINCT FROM OLD.scenario_id
       OR NEW.campaign_ref IS DISTINCT FROM OLD.campaign_ref
       OR NEW.campaign_revision IS DISTINCT FROM OLD.campaign_revision
       OR NEW.category IS DISTINCT FROM OLD.category
       OR NEW.sku IS DISTINCT FROM OLD.sku
       OR NEW.store_scope IS DISTINCT FROM OLD.store_scope
       OR NEW.business_date IS DISTINCT FROM OLD.business_date
       OR NEW.knowledge_cutoff IS DISTINCT FROM OLD.knowledge_cutoff
       OR NEW.window_start IS DISTINCT FROM OLD.window_start
       OR NEW.window_end IS DISTINCT FROM OLD.window_end
       OR NEW.action IS DISTINCT FROM OLD.action
       OR NEW.recommended_discount_pct IS DISTINCT FROM OLD.recommended_discount_pct
       OR NEW.recommended_promo_price IS DISTINCT FROM OLD.recommended_promo_price
       OR NEW.regular_price IS DISTINCT FROM OLD.regular_price
       OR NEW.currency IS DISTINCT FROM OLD.currency
       OR NEW.net_contribution IS DISTINCT FROM OLD.net_contribution
       OR NEW.delta_vs_baseline IS DISTINCT FROM OLD.delta_vs_baseline
       OR NEW.conservative_delta IS DISTINCT FROM OLD.conservative_delta
       OR NEW.upside_delta IS DISTINCT FROM OLD.upside_delta
       OR NEW.break_even_units IS DISTINCT FROM OLD.break_even_units
       OR NEW.first_strictly_profitable_units IS DISTINCT FROM OLD.first_strictly_profitable_units
       OR NEW.available_stock_units IS DISTINCT FROM OLD.available_stock_units
       OR NEW.fulfilled_units IS DISTINCT FROM OLD.fulfilled_units
       OR NEW.unmet_demand_units IS DISTINCT FROM OLD.unmet_demand_units
       OR NEW.funding_applied IS DISTINCT FROM OLD.funding_applied
       OR NEW.incremental_fixed_cost IS DISTINCT FROM OLD.incremental_fixed_cost
       OR NEW.requires_escalation IS DISTINCT FROM OLD.requires_escalation
       OR NEW.reason_codes IS DISTINCT FROM OLD.reason_codes
       OR NEW.alternatives_json IS DISTINCT FROM OLD.alternatives_json
       OR NEW.explanation IS DISTINCT FROM OLD.explanation
       OR NEW.policy_version IS DISTINCT FROM OLD.policy_version
       OR NEW.policy_digest IS DISTINCT FROM OLD.policy_digest
       OR NEW.calculation_version IS DISTINCT FROM OLD.calculation_version
       OR NEW.evidence_ids IS DISTINCT FROM OLD.evidence_ids
       OR NEW.evidence_fingerprint IS DISTINCT FROM OLD.evidence_fingerprint
       OR NEW.content_checksum IS DISTINCT FROM OLD.content_checksum
       OR NEW.impact_classification IS DISTINCT FROM OLD.impact_classification
       OR NEW.execution_status IS DISTINCT FROM OLD.execution_status
       OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
       OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
        RAISE EXCEPTION 'immutable fields of promotion.recommendation cannot be modified';
    END IF;
    RETURN NEW;
END;
$$;

-- Enforce matching checksum & PENDING status even on direct SQL inserts into promotion.decision
CREATE OR REPLACE FUNCTION promotion.guard_decision_insert()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
DECLARE
    rec_status TEXT;
    rec_chk TEXT;
BEGIN
    SELECT status, content_checksum INTO rec_status, rec_chk
    FROM promotion.recommendation
    WHERE recommendation_id = NEW.recommendation_id;
    IF rec_status IS NULL THEN
        RAISE EXCEPTION 'promotion recommendation % does not exist', NEW.recommendation_id;
    END IF;
    IF rec_status <> 'PENDING' THEN
        RAISE EXCEPTION 'cannot insert decision for non-PENDING promotion recommendation (status=%)', rec_status;
    END IF;
    IF NEW.shown_checksum IS DISTINCT FROM rec_chk THEN
        RAISE EXCEPTION 'shown_checksum mismatch on direct decision insert';
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_guard_promo_decision_insert ON promotion.decision;
CREATE TRIGGER trg_guard_promo_decision_insert
    BEFORE INSERT ON promotion.decision
    FOR EACH ROW EXECUTE FUNCTION promotion.guard_decision_insert();
