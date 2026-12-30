-- 025: Phase 8B Stage 2.1 per-user notification read receipts.
-- Forward-only additive migration; preserves collaboration.notification rows,
-- historical timestamps, and direct-recipient read_at semantics.
--
-- Compatibility rule:
--   - Direct-recipient notifications (recipient_actor_id IS NOT NULL) continue using
--     collaboration.notification.read_at.
--   - Role-broadcast notifications (recipient_actor_id IS NULL) derive each principal's
--     effective read_at solely from collaboration.notification_receipt for that actor.
--     Legacy shared read_at values on broadcast rows are NOT migrated into synthetic
--     per-user receipts; missing receipts are treated as unread.

CREATE TABLE IF NOT EXISTS collaboration.notification_receipt (
    notification_id     uuid NOT NULL REFERENCES collaboration.notification(notification_id) ON DELETE CASCADE,
    recipient_actor_id  text NOT NULL CHECK (char_length(trim(recipient_actor_id)) > 0),
    read_at             timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (notification_id, recipient_actor_id)
);

CREATE INDEX IF NOT EXISTS ix_collab_notif_receipt_actor
    ON collaboration.notification_receipt (recipient_actor_id, read_at DESC);
