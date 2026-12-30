# Operational Security Guide & Runbooks (SEC-011)

This document captures the operational security architecture, hosting-layer SPA requirements, PostgreSQL backup/recovery procedures, proxy/rate-limit constraints, and remaining pre-production limitations for the Dynamic Pricing platform.

Companion guides:
- [Authentication Setup](auth-setup.md)
- [PostgreSQL Least-Privilege Roles & TLS Security Guide](db-security.md)

---

## 1. OIDC Multi-Role Precedence & Governance Decision

### Current Implementation (`infra/oidc.py`)
When `verify_entra_jwt()` validates a Microsoft Entra ID Bearer JWT, it extracts all string entries in the `roles` claim, filters them strictly through the server-side allowlist `_load_role_map(settings)` (default `DEFAULT_ROLE_MAP`), rejects unmapped/empty tokens with HTTP `403`, and applies deterministic highest-privilege precedence (`infra/oidc.py` lines 273–281):

1. `category_director`
2. `pricing_manager`
3. `employee_contributor`
4. `viewer`

`allowed_categories` is resolved separately from server-controlled `OIDC_CATEGORY_MAP_JSON` via `_load_category_scope(settings, oid=..., role=...)` — never from token claims or request headers.

### Privilege Implications
- If an Entra user holds multiple app-role assignments simultaneously (for example `Viewer` and `CategoryDirector`, or `PricingManager` and `CategoryDirector`), the token resolves exclusively to the highest-privilege mapped role (`category_director`), granting director approval/escalation authority within that user's/role's server-configured category scope.
- Category scope checks lookup by `oid` first, then resolved internal `role`; if both `oid` and `role` are unmapped, access fails closed with `frozenset()` (`0` categories).
- **Important:** Role-resolution behaviour is intentionally preserved in Phase 1 and **must not be changed** without an explicit enterprise RBAC policy approval.

### Required Enterprise RBAC Decision (Pre-Entra Go-Live)
Before enabling `AUTH_MODE=oidc` in staging/production, IAM/Security owners must formally decide between:
1. **Option A — Mutually Exclusive Entra App-Role Assignment (Recommended):** Enforce single-role-per-user governance in Entra ID Access Reviews / PIM and consider failing closed with HTTP `403` if `len(mapped_roles) > 1` so unintended privilege escalation from dual assignment cannot occur silently.
2. **Option B — Retain Highest-Privilege Precedence:** Keep current precedence documented as intended policy (for example when Entra dynamic groups temporarily overlap during promotion/acting-director coverage) and audit multi-role claims via Entra sign-in logs.

---

## 2. Production SPA Hosting-Layer Security Headers (`ui/cockpit/dist/`)

The FastAPI backend attaches `SecurityHeadersMiddleware` headers (`API_CSP`, HSTS, `X-Content-Type-Options`, `Referrer-Policy`, `X-Frame-Options`, `Cache-Control: no-store`) to `/api/*` responses. When the Vite-built React SPA (`ui/cockpit/dist/`) is served in production by an external reverse proxy, CDN, or object/static web host (note: exact hosting platform is not assumed in this repository), the **hosting edge itself** must configure equivalent browser security headers on HTML and static asset responses.

| Header / Policy | Hosting-Layer Requirement for SPA (`ui/cockpit/dist/`) | Rationale / Source Verification |
|---|---|---|
| `Content-Security-Policy` | `default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self'; connect-src 'self' https://login.microsoftonline.com <VITE_API_BASE_URL>; frame-ancestors 'none'; base-uri 'self'; form-action 'self'; object-src 'none'` | Built SPA uses local bundle scripts/SVGs (`ui/cockpit/index.html`, no third-party CDNs) and MSAL OIDC connects only to `https://login.microsoftonline.com/<tenantId>` (`ui/cockpit/src/auth/authConfig.ts`) plus `VITE_API_BASE_URL` when API is cross-origin. Audit inline styles before tightening `style-src`. |
| `Strict-Transport-Security` | `max-age=31536000` (append `; includeSubDomains` only if all subdomains support HTTPS; omit `preload` unless domain-wide preload is approved) | Emitted only over HTTPS; enforces TLS across SPA origin. |
| `X-Content-Type-Options` | `nosniff` | Prevents MIME sniffing on JS/CSS/JSON assets. |
| `Referrer-Policy` | `strict-origin-when-cross-origin` | Prevents leaking SPA query/path state across third-party navigation. |
| `X-Frame-Options` | `DENY` (alongside CSP `frame-ancestors 'none'`) | Blocks clickjacking of approval/Team Review workflows. |
| `Cache-Control` (HTML) | `no-store` (or `no-cache, must-revalidate`) on `/` and `index.html` | Prevents stale entrypoint HTML after release; ensures immediate pickup of updated chunk hashes and auth checks. |
| `Cache-Control` (Assets) | `public, max-age=31536000, immutable` on content-hashed `/assets/*` | Safe long-lived caching only for Vite-hashed filenames while keeping HTML uncached. |
| API Origin Restriction | Prefer same-origin reverse proxying (`/api/*` routed to FastAPI) or restrict `VITE_API_BASE_URL` strictly to the canonical HTTPS API origin matching backend `UI_ORIGIN` | `isSameBackendTarget()` refuses to attach Bearer tokens to third-party origins, and FastAPI CORS rejects non-`UI_ORIGIN` browsers. |

---

## 3. PostgreSQL Backup and Recovery Runbook

> Never execute destructive restore commands against active production or protected local databases (`uc4`, `uc4_demo`, `uc4_provenance_demo`, `uc4_collaboration_demo`). Run restore drills solely against disposable isolated instances.

### A. Backup Strategy, Encryption, Retention & WAL Archiving
1. **Continuous Physical Backups + WAL Archiving (PITR):**
   - Enable `wal_level = replica`, `archive_mode = on`, and encrypted `archive_command` (or managed PostgreSQL provider automated PITR snapshots + continuous WAL shipping) supporting point-in-time recovery within defined RPO targets.
   - Maintain scheduled daily physical base backups.
2. **Scheduled Logical Snapshots:**
   - Capture periodic `pg_dump -Fc` custom-format logical dumps (excluding cluster globals or capturing globals separately via `pg_dumpall --globals-only`) using a dedicated read-only backup credential (`uc4_readonly` for schema/table data, or managed provider backup identity — never `uc4_app`).
3. **Backup Encryption & Separation of Duties:**
   - All snapshots, logical dumps, and archived WAL segments **must** be encrypted at rest using KMS-managed keys (AES-256) and transmitted over TLS.
   - Backup storage write credentials and KMS decrypt permissions must be isolated from `uc4_app` runtime credentials so a runtime compromise cannot delete or forge historical backups or audit logs.
4. **Retention:**
   - Retain daily backups and WAL history according to organizational compliance/audit policy (minimum 30–90 days for financial/audit evidence retention, plus tested archival lifecycle rules).

### B. Ordered Restore Procedure (Target Disposable / Recovery Database)
1. **Provision clean target PostgreSQL 16 instance/database** with TLS (`sslmode=verify-full`) and distinct roles (`uc4_migrator`, `uc4_app`, `uc4_readonly`) via `python -m db.provision_roles --admin-url "$PG_ADMIN_URL" --db <target_db> --phase roles`.
2. **Restore backup into `<target_db>`** (`pg_restore --clean --if-exists --no-owner` or managed PITR target restore, preserving all 13 schemas: `collaboration`, `promotion`, `forecasting`, `commodity`, `commercial`, `events`, `inventory`, `llm`, `audit`, `decisions`, `recs`, `facts`, `core` and `public.schema_migrations`). If restored from another owner, transfer object ownership cleanly to `uc4_migrator` using `python -m db.provision_roles --admin-url "$PG_ADMIN_URL" --db <target_db> --phase grants --transfer-ownership`.
3. **Verify forward-only migration compatibility (`uc4_migrator`):**
   - Run `DATABASE_URL=<migrator_url_verify_full> python -m db.migrate` (never `--reset` in staging/production). Confirm only expected newer migrations apply cleanly and Migration 019+ immutability triggers remain intact.
4. **Reapply least-privilege grants (`uc4_migrator`):**
   - Run `python -m db.provision_roles --admin-url <migrator_url_verify_full> --db <target_db> --phase grants`.

### C. Post-Restore Audit, Trigger & Provenance Verification
Execute strictly with read-only `uc4_readonly` / `scripts/ci_verify_db.py` before cutting traffic over:
1. Verify `public.schema_migrations` matches expected migration count (`001` through latest).
2. Verify `audit.verify_chain(conn)` returns `valid: true` with zero sequence gaps or hash mismatches across `audit.log`.
3. Verify Migration 019 immutability triggers on `commercial.recommendation` (`trg_comm_rec_immutable_provenance`, `trg_comm_rec_no_truncate`) and append-only triggers (`trg_inv_eta_rev_append_only`, etc.) have `tgenabled = 'O'`.
4. Verify recommendation `evidence_snapshot`, `evidence_fingerprint`, and `content_checksum` counts and `collaboration.*` table row counts/FK integrity match expected recovery checkpoints.

### D. Periodic Restore Drills
- Conduct a documented **quarterly restore drill** into an isolated disposable environment verifying end-to-end backup decryption, PITR/logical restore timing (RTO/RPO measurement), least-privilege role verification, `audit.verify_chain()`, and read-only FastAPI startup checks.

---

## 4. Production Reverse Proxy & Rate-Limit Requirements

### Reverse Proxy & HSTS Behaviour (`infra/security.py`, `infra/settings.py`)
- **`TRUST_PROXY_HEADERS`** defaults to `false`. Leave it `false` whenever FastAPI receives direct traffic; enable it (`true`) **only** behind a trusted TLS-terminating reverse proxy.
- **`TRUSTED_PROXY_IPS`** restricts proxy header acceptance (`X-Forwarded-For`, `X-Forwarded-Proto`) to explicit reverse-proxy peer IPs. Spoofed forwarding headers from untrusted peers are ignored even when `TRUST_PROXY_HEADERS=true`.
- **`Strict-Transport-Security` (HSTS):** Emitted automatically by `SecurityHeadersMiddleware` **strictly** when `APP_ENV` is `staging` or `production` **and** the request arrives over HTTPS (`scheme == 'https'`, or `X-Forwarded-Proto: https` from an allowed proxy IP). Local HTTP development never receives HSTS.

### Single-Process Rate-Limit Limitation (`RateLimitMiddleware`)
- `RateLimitMiddleware` maintains sliding-window counters in a thread-safe, memory-bounded in-process `OrderedDict` (with expired-bucket eviction and `RATE_LIMIT_MAX_BUCKETS` overflow bucket).
- **Operational limitation:** Limits are scoped **per Python worker/replica process** and reset on process restart or deployment rollover.
- **Multi-replica requirement:** Before scaling FastAPI beyond one worker/replica (`uvicorn --workers > 1` or multi-pod deployment), replace `RateLimitMiddleware`'s in-memory storage with a **shared distributed store such as Redis** (or enforce global rate limiting at the API gateway/reverse proxy) so limits hold across replicas. Local single-node development does not require Redis.

---

## 5. Classified Existing Security Limitations

| Limitation | Classification | Current State & Required Action |
|---|---|---|
| Single-process in-memory `RateLimitMiddleware` | **Deployment architecture limitation** | Bounded and safe per process; replace with shared store (e.g., Redis or gateway rate limiter) prior to horizontal multi-worker/multi-replica scaling. |
| Production TLS reverse proxy (`TRUST_PROXY_HEADERS` / `TRUSTED_PROXY_IPS` & SPA edge headers) | **Production configuration requirement** | Application middleware and docs are in place; production ingress/CDN must configure TLS termination, exact `TRUSTED_PROXY_IPS`, and hosting-layer SPA CSP/HSTS/cache headers. |
| Actual production PostgreSQL CA certificate bundle (`sslrootcert` / `DB_SSLROOTCERT`) | **Production configuration requirement** | Code fails closed unless `sslmode=verify-full` and a readable CA source or `system` trust store is provided; real managed-Postgres CA certs and DNS SAN verification must be provisioned per environment. |
| Production Microsoft Entra ID tenant/app configuration (`OIDC_*`, `VITE_ENTRA_*`, `OIDC_CATEGORY_MAP_JSON`) | **Production configuration requirement & Outstanding operational decision** | Fail-closed OIDC validation is verified against RS256 JWKS mocks; real Entra tenant app registration, delegated scope, `oid`/role category mappings, and **multi-role RBAC policy approval (Section 1)** must be completed before prod cutover. |
| Real non-production Microsoft Entra ID tenant OIDC smoke test | **Outstanding operational validation / configuration requirement** | Local and CI tests verify OIDC semantics via deterministic RSA keys cleanly without credentials; a live smoke test against a non-production Entra ID tenant is still required prior to production cutover. |

> **Verification scope note:** Passing local and GitHub Actions security/functional tests proves application controls fail closed and scanner gates pass on this codebase; it does **not** by itself certify live cloud infrastructure, external reverse proxies, or tenant Entra ID registrations until those production configuration requirements and non-prod tenant smoke tests are executed.
