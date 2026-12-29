-- 024: Phase 7B-3 employee submissions, manager review queue, team escalation,
-- and role-scoped workflow notifications.
-- Forward-only additive migration; never alters migrations 001–023 or
-- commercial.recommendation immutability guarantees.

CREATE SCHEMA IF NOT EXISTS collaboration;

CREATE TABLE IF NOT EXISTS collaboration.submission (
    submission_id             uuid PRIMARY KEY,
    author_id                 text NOT NULL,
    author_role               text NOT NULL,
    title                     text NOT NULL CHECK (char_length(trim(title)) >= 3),
    description               text NOT NULL CHECK (char_length(trim(description)) >= 10),
    submission_type           text NOT NULL CHECK (submission_type IN (
        'COMPETITOR_PRICE_OBSERVATION',
        'CUSTOMER_FEEDBACK',
        'PROMOTION_PERFORMANCE',
        'INVENTORY_ISSUE',
        'COMMODITY_PRICE_CHANGE',
        'SUPPLIER_CONCERN',
        'PRICING_OPPORTUNITY',
        'OTHER'
    )),
    sku                       text,
    category                  text NOT NULL,
    store_id                  text,
    priority                  text NOT NULL DEFAULT 'NORMAL' CHECK (priority IN ('LOW', 'NORMAL', 'HIGH', 'URGENT')),
    reason_for_attention      text NOT NULL DEFAULT '',
    evidence_refs             jsonb NOT NULL DEFAULT '[]'::jsonb,
    status                    text NOT NULL DEFAULT 'DRAFT' CHECK (status IN (
        'DRAFT',
        'SUBMITTED',
        'UNDER_REVIEW',
        'INFORMATION_REQUESTED',
        'ACCEPTED',
        'DECLINED',
        'CONVERTED_TO_RECOMMENDATION',
        'CLOSED'
    )),
    assigned_manager_id       text,
    linked_recommendation_id  uuid,
    decision_reason           text,
    idempotency_key           text UNIQUE,
    version                   integer NOT NULL DEFAULT 1 CHECK (version >= 1),
    created_at                timestamptz NOT NULL DEFAULT now(),
    submitted_at              timestamptz,
    updated_at                timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_collab_sub_author ON collaboration.submission (author_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS ix_collab_sub_cat_status ON collaboration.submission (category, status, updated_at DESC);

CREATE TABLE IF NOT EXISTS collaboration.submission_comment (
    comment_id      uuid PRIMARY KEY,
    submission_id   uuid NOT NULL REFERENCES collaboration.submission(submission_id) ON DELETE CASCADE,
    author_id       text NOT NULL,
    author_role     text NOT NULL,
    comment_kind    text NOT NULL DEFAULT 'NOTE' CHECK (comment_kind IN (
        'NOTE', 'INFO_REQUEST', 'INFO_RESPONSE', 'REVIEW_NOTE', 'DECLINE_REASON', 'CONVERSION_NOTE'
    )),
    body            text NOT NULL CHECK (char_length(trim(body)) >= 3),
    created_at      timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_collab_comment_sub ON collaboration.submission_comment (submission_id, created_at ASC);

CREATE TABLE IF NOT EXISTS collaboration.submission_transition (
    transition_id   uuid PRIMARY KEY,
    submission_id   uuid NOT NULL REFERENCES collaboration.submission(submission_id) ON DELETE CASCADE,
    from_status     text,
    to_status       text NOT NULL,
    actor_id        text NOT NULL,
    actor_role      text NOT NULL,
    reason          text,
    correlation_id  uuid,
    created_at      timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_collab_trans_sub ON collaboration.submission_transition (submission_id, created_at ASC);

CREATE TABLE IF NOT EXISTS collaboration.team_escalation (
    escalation_id           uuid PRIMARY KEY,
    recommendation_id       uuid NOT NULL REFERENCES commercial.recommendation(recommendation_id),
    source_submission_id    uuid REFERENCES collaboration.submission(submission_id),
    submitting_manager_id   text NOT NULL,
    submitting_manager_role text NOT NULL,
    category                text NOT NULL,
    shown_checksum          text NOT NULL CHECK (shown_checksum ~ '^[0-9a-f]{64}$'),
    escalation_reason       text NOT NULL CHECK (char_length(trim(escalation_reason)) >= 3),
    status                  text NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN', 'APPROVED', 'REJECTED')),
    resolved_by             text,
    resolved_role           text,
    resolution_reason       text,
    created_at              timestamptz NOT NULL DEFAULT now(),
    resolved_at             timestamptz
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_collab_open_escalation_rec
    ON collaboration.team_escalation (recommendation_id)
    WHERE status = 'OPEN';

CREATE INDEX IF NOT EXISTS ix_collab_esc_cat_status ON collaboration.team_escalation (category, status, created_at DESC);

CREATE TABLE IF NOT EXISTS collaboration.notification (
    notification_id     uuid PRIMARY KEY,
    recipient_role      text,
    recipient_actor_id  text,
    category            text,
    event_type          text NOT NULL,
    target_type         text NOT NULL,
    target_id           text NOT NULL,
    title               text NOT NULL,
    detail              text NOT NULL,
    created_at          timestamptz NOT NULL DEFAULT now(),
    read_at             timestamptz
);

CREATE INDEX IF NOT EXISTS ix_collab_notif_recipient
    ON collaboration.notification (recipient_actor_id, recipient_role, created_at DESC);
