# UC4 Phase 5.1 Known Limitations

This repository implements a **synthetic-data, human-in-the-loop demonstration** for the TCS × HITK Dynamic Pricing collaboration. It is **not** a production retail deployment.

1. **Synthetic data only:** All products, prices, sales, stock snapshots, competitor quotes, commodity indices, and supplier funding terms come from deterministic mock generators and fixtures. No real-world retail accuracy, elasticity, or profit-lift claim is made.
2. **Demo-header authentication:** Interactive cockpit sessions use `AUTH_MODE=demo` headers mapped to simulated identities (`demo.viewer`, `demo.pricing.manager`, `demo.category.director`, etc.). Production defaults fail closed (`AUTH_MODE=deny`), and enterprise OIDC/SAML SSO with signed JWTs is out of scope for Phase 5.1.
3. **Policy assumptions:** Business thresholds, price-response multipliers, halo margins, FX assumptions, and portfolio budgets reside in `policy/*.json` and remain subject to business validation. See [../assumptions.md](../assumptions.md) and [../uc4-limitations-and-resolution-register.md](../uc4-limitations-and-resolution-register.md).
4. **No autonomous execution:** Every decision persists with `DISABLED_NO_COMMERCIAL_ACTION_EXECUTED` or `DISABLED_NO_PROMOTION_EXECUTED`. No POS, ERP, store price, transfer, or purchase order is executed automatically.
5. **Chromium-only live browser certification:** Live Playwright acceptance runs in Chromium. Firefox and WebKit are not installed or certified locally.
6. **Optional local LLM:** Template explanations are the deterministic default in CI and acceptance (`LLM_ENABLED=false`). Live Ollama inference requires a separate local daemon and passes through groundedness checks before display.
7. **Customer Intent deferred:** Customer Intent (`FR-4.05`) is **not** implemented in Phase 5.1 and belongs to Phase 6.
