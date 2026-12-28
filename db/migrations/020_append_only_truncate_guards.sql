-- 020: Phase 4 append-only TRUNCATE statement guards for immutable evidence/audit tables.
-- Forward-only additive migration; never modifies migrations 001 through 019.
-- Matches inventory.* (005) and events.* (010/011) TRUNCATE protection.
-- Preserves DROP SCHEMA ... CASCADE (db.migrate --reset) and pg_dump/pg_restore (COPY).

CREATE OR REPLACE FUNCTION public.forbid_truncate_append_only()
RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION '%.% is append-only/immutable (TRUNCATE not allowed)', TG_TABLE_SCHEMA, TG_TABLE_NAME;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_comm_rec_no_truncate ON commercial.recommendation;
CREATE TRIGGER trg_comm_rec_no_truncate
    BEFORE TRUNCATE ON commercial.recommendation
    FOR EACH STATEMENT EXECUTE FUNCTION public.forbid_truncate_append_only();

DROP TRIGGER IF EXISTS trg_audit_log_no_truncate ON audit.log;
CREATE TRIGGER trg_audit_log_no_truncate
    BEFORE TRUNCATE ON audit.log
    FOR EACH STATEMENT EXECUTE FUNCTION public.forbid_truncate_append_only();

DROP TRIGGER IF EXISTS trg_comm_quote_no_truncate ON commodity.market_quote;
CREATE TRIGGER trg_comm_quote_no_truncate
    BEFORE TRUNCATE ON commodity.market_quote
    FOR EACH STATEMENT EXECUTE FUNCTION public.forbid_truncate_append_only();
