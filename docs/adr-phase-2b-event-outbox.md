# ADR: Phase 2B Part I — PostgreSQL Transactional Event Outbox

- **Status:** Implemented locally (pending Phase 2B-4 business producer integration)
- **Date:** 2026-12-22
- **Interim owner:** `Promothesh Chatterjee`
- **Migration:** `db/migrations/010_event_outbox.sql`

## 1. Decision & Rationale
Use PostgreSQL (`events` schema) as the durable transactional event store rather than introducing Kafka, Redis, RabbitMQ, or Celery in the synthetic-data MVP. This delivers **at-least-once** delivery with **idempotent database-local consumer effects**, atomic business+event commits, safe concurrent claiming (`FOR UPDATE SKIP LOCKED`), lease fencing, bounded retries, dead-letter handling, and full auditability with zero new dependencies.

## 2. Supported Event Contracts (`contracts/events.py`)
- `competitive.recommendation.created.v1` (`1.0.0`)
- `inventory.snapshot.created.v1` (`1.0.0`)
- `inventory.receipt.recorded.v1` (`1.0.0`)
- `inventory.reservation.changed.v1` (`1.0.0`)

Events carry immutable source identifiers and evidence fingerprints only — never secrets, unnecessary PII, or execution authorization.

## 3. Guarantees & Tradeoffs
- **Atomic publication:** `publish_event(conn, envelope)` participates strictly in the caller's transaction; exact replay returns `EXACT_REPLAY`, conflicting semantic replay raises `EventConflictError`.
- **Non-retroactive subscriptions:** Late subscribers do not silently replay historical events.
- **At-least-once + fenced consumer idempotency:** Consumer side effects, immutable `events.consumer_receipt` (unique `(consumer_id, event_id)`), and `SUCCEEDED` transitions commit atomically under active `(lease_token, lease_generation)` verification.
- **Per-aggregate ordering:** Events with `aggregate_version > 1` wait until prior versions for the same `(aggregate_type, aggregate_id, scenario_id, consumer_id)` reach `SUCCEEDED`.
## 5. Phase 2B Part II — Business Producer Integration & Reference Consumers

- **Migration `011_event_projections.sql`:** Adds append-only `events.recommendation_projection` and `events.inventory_evidence_projection` read-models (triggers block `UPDATE`/`DELETE`/`TRUNCATE`).
- **Four atomic business producers (same `conn`/transaction):**
  1. `agents/competitive/store.py::save()` → `competitive.recommendation.created.v1`
  2. `infra/inventory_store.py::persist_snapshot()` → `inventory.snapshot.created.v1`
  3. `infra/inventory_store.py::record_inbound_receipt()` → `inventory.receipt.recorded.v1`
  4. `infra/inventory_store.py::insert_reservations()` & `transition_reservation()` → `inventory.reservation.changed.v1`
- **Reference consumers (`infra/events/reference_consumers.py`):** `commercial.recommendation_projection.v1` and `inventory.evidence_projection.v1` (explicit opt-in registration via `register_reference_subscriptions()`, never auto-started in FastAPI).
- **Verified acceptance:** `270 passed, 0 failed` (`contracts/events.py` `98%`, `infra/events/consumer.py` `98%`, `infra/events/retry.py` `100%`, `engines/competitive.py` `100%`, combined event+engine `97%`).

## 6. Phase 2B-A1 Independent Review Remediation
- **A1-01 (Lease wall-clock correctness):** Replaced `now()` with `clock_timestamp()` in all lease expiration, claim eligibility, recovery, acknowledgement, and retry scheduling predicates so long-running open transactions cannot pass lease checks with a stale transaction-start timestamp.
- **A1-02 (Ordering & late subscribers):** `claim_deliveries()` uses an `INNER JOIN` on `events.delivery` for the same `consumer_id` so unsubscribed event types and pre-subscription events never permanently block newer versions.
- **A1-03 (World-version isolation):** Forward-only migration `012_event_ordering_and_world_isolation.sql` replaces `ix_events_outbox_agg_version` with a null-safe unique index including `COALESCE(world_version, '')`. Ordering predicates use `IS NOT DISTINCT FROM` on `world_version`.
- **A1-04 / A1-05 (Real fault injection):** Verified long-running stale-handler rollback (`clock_timestamp()`), real subprocess termination after claim (`F04`), and real `pg_terminate_backend()` on a dedicated test-owned session (`F10`).
- **A1-07 (Requeue auth):** `requeue_dead_letter()` enforces deny-by-default `operator_role == "EVENT_OPERATOR"`.

## 7. Phase 2B-M Final Hardening & Branch Consolidation
- **M01 (Fail-closed dead-letter requeue):** Removed default privileged role; `operator_role` defaults to `None` and omitting/blank/wrong roles raise `RequeueError` (simulated MVP operator context; production IdP/RBAC deferred to Phase 7).
- **M02 (Real pre-commit & post-commit crash):** Verified with isolated subprocess kills (`test_m02_real_subprocess_post_commit_and_pre_commit_crash`). Effect, receipt, and `SUCCEEDED` share one atomic PostgreSQL transaction, eliminating any post-commit/pre-ack gap.
- **M03 (Ordering guarantee):** Explicitly **`ORDERED_EXISTING_PREDECESSORS`** scoped by `(aggregate_type, aggregate_id, COALESCE(world_version, ''), scenario_id, consumer_id)` — NOT global or strict contiguous gap-blocking across unsubscribed event types or pre-subscription events.
- **M04 / M05 (CI & Governance):** Added `Promothesh/mvp1` to `.github/workflows/ci.yml` push triggers and documented permanent strategy in `docs/development-branch-strategy.md`.

## 4. Diagrams

### Atomic Event Publication
```mermaid
sequenceDiagram
    participant App as Caller Transaction
    participant Biz as Business Table
    participant Out as events.outbox
    participant Del as events.delivery
    App->>Biz: write business row
    App->>Out: publish_event(conn, envelope)
    Out->>Del: fan-out to active subscriptions
    App-->>Biz: single COMMIT or ROLLBACK
```

### Delivery State Transitions
```mermaid
stateDiagram-v2
    [*] --> PENDING
    PENDING --> PROCESSING: claim (SKIP LOCKED)
    RETRY_WAIT --> PROCESSING: claim after backoff
    PROCESSING --> SUCCEEDED: fenced ack + receipt
    PROCESSING --> RETRY_WAIT: retryable error / lease expired
    PROCESSING --> DEAD_LETTER: permanent error / max attempts
    DEAD_LETTER --> PENDING: admin requeue (logged)
```

### Consumer Processing & Receipt Persistence
```mermaid
sequenceDiagram
    participant W as Worker
    participant DB as PostgreSQL
    W->>DB: BEGIN
    W->>DB: check events.consumer_receipt (consumer_id, event_id)
    alt no receipt yet
        W->>DB: execute idempotent handler(conn, envelope)
    end
    W->>DB: ack_delivery (verify lease_token & generation + insert receipt + SUCCEEDED)
    W->>DB: COMMIT
```

### Worker Crash & Lease Recovery
```mermaid
sequenceDiagram
    participant WA as Worker A
    participant DB as PostgreSQL
    participant WB as Worker B
    WA->>DB: claim (gen=1, lease expires t+30s)
    Note over WA: crash / pause past t+30s
    WB->>DB: recover_expired_leases() -> RETRY_WAIT
    WB->>DB: claim (gen=2)
    WA-->>DB: late ack (gen=1) -> InvalidLeaseError (STALE_REJECTED)
    WB->>DB: ack (gen=2) -> SUCCEEDED
```
