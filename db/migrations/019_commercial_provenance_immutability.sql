-- 019: Phase 6B immutability protection for commercial.recommendation provenance.
-- Forward-only additive migration; never modifies migrations 001 through 018.
-- Blocks DELETE and any UPDATE that mutates frozen decision content, upstream
-- references, evidence_snapshot, evidence_fingerprint, or content_checksum.
-- Permits legitimate lifecycle status transitions from PENDING only
-- (e.g., decide_recommendation -> APPROVED/REJECTED, supersede_pending -> SUPERSEDED).

CREATE OR REPLACE FUNCTION commercial.enforce_recommendation_immutability()
RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'commercial.recommendation is immutable (DELETE not allowed)';
    END IF;

    IF NEW.recommendation_id IS DISTINCT FROM OLD.recommendation_id
        OR NEW.run_id IS DISTINCT FROM OLD.run_id
        OR NEW.agent_id IS DISTINCT FROM OLD.agent_id
        OR NEW.agent_version IS DISTINCT FROM OLD.agent_version
        OR NEW.world_version IS DISTINCT FROM OLD.world_version
        OR NEW.scenario_id IS DISTINCT FROM OLD.scenario_id
        OR NEW.sku IS DISTINCT FROM OLD.sku
        OR NEW.category IS DISTINCT FROM OLD.category
        OR NEW.location_scope IS DISTINCT FROM OLD.location_scope
        OR NEW.origin_date IS DISTINCT FROM OLD.origin_date
        OR NEW.selected_action IS DISTINCT FROM OLD.selected_action
        OR NEW.alternatives IS DISTINCT FROM OLD.alternatives
        OR NEW.revenue_impact_vs_hold IS DISTINCT FROM OLD.revenue_impact_vs_hold
        OR NEW.gross_margin_impact_vs_hold IS DISTINCT FROM OLD.gross_margin_impact_vs_hold
        OR NEW.net_contribution_low IS DISTINCT FROM OLD.net_contribution_low
        OR NEW.net_contribution_high IS DISTINCT FROM OLD.net_contribution_high
        OR NEW.stock_feasible IS DISTINCT FROM OLD.stock_feasible
        OR NEW.financial_status IS DISTINCT FROM OLD.financial_status
        OR NEW.risk_classification IS DISTINCT FROM OLD.risk_classification
        OR NEW.assumption_sensitive IS DISTINCT FROM OLD.assumption_sensitive
        OR NEW.escalation_required IS DISTINCT FROM OLD.escalation_required
        OR NEW.execution_status IS DISTINCT FROM OLD.execution_status
        OR NEW.explanation IS DISTINCT FROM OLD.explanation
        OR NEW.explanation_source IS DISTINCT FROM OLD.explanation_source
        OR NEW.competitive_ref_id IS DISTINCT FROM OLD.competitive_ref_id
        OR NEW.inventory_ref_id IS DISTINCT FROM OLD.inventory_ref_id
        OR NEW.commodity_ref_id IS DISTINCT FROM OLD.commodity_ref_id
        OR NEW.policy_version IS DISTINCT FROM OLD.policy_version
        OR NEW.calculation_version IS DISTINCT FROM OLD.calculation_version
        OR NEW.evidence_fingerprint IS DISTINCT FROM OLD.evidence_fingerprint
        OR NEW.content_checksum IS DISTINCT FROM OLD.content_checksum
        OR NEW.requires_human_approval IS DISTINCT FROM OLD.requires_human_approval
        OR NEW.estimation_flag IS DISTINCT FROM OLD.estimation_flag
        OR NEW.reason_codes IS DISTINCT FROM OLD.reason_codes
        OR NEW.assumptions IS DISTINCT FROM OLD.assumptions
        OR NEW.evidence_snapshot IS DISTINCT FROM OLD.evidence_snapshot
        OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key
        OR NEW.expires_at IS DISTINCT FROM OLD.expires_at
        OR NEW.created_at IS DISTINCT FROM OLD.created_at
    THEN
        RAISE EXCEPTION 'commercial.recommendation immutable provenance/content fields cannot be modified';
    END IF;

    IF NEW.status IS DISTINCT FROM OLD.status AND OLD.status <> 'PENDING' THEN
        RAISE EXCEPTION 'commercial.recommendation terminal status % cannot transition to %', OLD.status, NEW.status;
    END IF;

    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_comm_rec_immutable_provenance ON commercial.recommendation;
CREATE TRIGGER trg_comm_rec_immutable_provenance
    BEFORE UPDATE OR DELETE ON commercial.recommendation
    FOR EACH ROW EXECUTE FUNCTION commercial.enforce_recommendation_immutability();
