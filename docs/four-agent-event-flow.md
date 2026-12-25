# Four-Agent Event-Driven Architecture Flow

```text
[Market Quote Ingest] ──(commodity.quote.observed/corrected.v1)──┐
                                                                 ▼
                                                [Commodity Intelligence Agent]
                                                (commodity_intelligence_agent.v1)
                                                                 │
                                     commodity.cost_estimated.v1 │
                                     commodity.recommendation.created.v1
                                                                 ▼
[Competitive Agent] ──(competitive.recommendation.created.v1)──► [Commercial Decision Agent]
         │                                                       (commercial_decision_agent.v1)
         ▼                                                                  │
[Inventory Allocation Agent] ──(inventory.recommendation.created.v1)────────┘
(inventory_allocation_agent.v1)                                             ▼
                                                                   [Human Approval API]
                                                                   (NO EXECUTION)
```

## Guarantees
- Zero direct agent-to-agent imports or function calls.
- Transactional outbox ensures business write, hash-chained audit entry, and outbox event commit atomically.
- Unique consumer receipts (`events.consumer_receipt`) prevent duplicate processing.
- Commercial agent never subscribes to `commercial.*` events (prevents circular amplification).
- Commodity agent ignores `QUARANTINED` quotes cleanly.
