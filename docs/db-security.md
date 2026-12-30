# PostgreSQL Least-Privilege Roles & TLS Security Guide (SEC-002)

This document defines the staging and production PostgreSQL role model, repeatable provisioning procedure, TLS transport verification rules, and row-level security assessment for the Dynamic Pricing platform.

---

## 1. Three Least-Privilege Roles

All three roles are provisioned with `LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOREPLICATION NOINHERIT`:

| Role | Purpose | Database / Schema Rights | Table & Sequence Privileges | Prohibited Operations |
|---|---|---|---|---|
| `uc4_migrator` | Schema migrations & ownership | `CONNECT`, `CREATE` on DB; owns schemas & objects it creates | Full DDL & owner DML during migrations | Cluster superuser (`SUPERUSER`, `CREATEDB`, `CREATEROLE`, `BYPASSRLS`) |
| `uc4_app` | FastAPI application runtime | `CONNECT` on DB; `USAGE` on `public` and 13 `APP_SCHEMAS` | `SELECT` on approved schemas + minimum `INSERT`/`UPDATE` (plus `DELETE` only on `collaboration.submission`) and `USAGE` only on `audit.log_seq_seq` | Any DDL (`CREATE`/`ALTER`/`DROP`), `TRUNCATE`, `CREATE ROLE`, `UPDATE`/`DELETE` on `audit.log`, `SET ROLE uc4_migrator` |
| `uc4_readonly` | Reporting & read-only inspection | `CONNECT` on DB; `USAGE` on `public` and 13 `APP_SCHEMAS` | `SELECT` only on all approved tables and metadata `SELECT` on sequences (`nextval` blocked) | Any `INSERT`, `UPDATE`, `DELETE`, `TRUNCATE`, DDL, sequence advance, or role assumption |

> Local Docker loopback development (`APP_ENV=development`, `AUTH_MODE=demo`, `uc4_collaboration_demo`) preserves its existing local setup without breaking loopback convenience.

---

## 2. Exact Provisioning Procedure (Fresh Staging / Production Database)

Do **not** embed database passwords in SQL files or Git. Inject role passwords through environment variables (`UC4_MIGRATOR_PASSWORD`, `UC4_APP_PASSWORD`, `UC4_READONLY_PASSWORD`) or interactive prompts:

1. **Create database and provision roles** (as initial provisioning admin):
   ```powershell
   # Target database must already exist (created by cloud managed Postgres / DBA)
   python -m db.provision_roles --admin-url "$PG_ADMIN_URL" --db uc4_prod --phase roles
   ```
2. **Apply all SQL migrations using `uc4_migrator`**:
   ```powershell
   $env:DATABASE_URL = "postgresql+psycopg://uc4_migrator:<MIGRATOR_PASSWORD>@<HOST>:5432/uc4_prod?sslmode=verify-full&sslrootcert=/etc/ssl/certs/postgres-ca.crt"
   python -m db.migrate
   ```
3. **Lock down `PUBLIC`, apply least-privilege grants, and register default privileges**:
   ```powershell
   python -m db.provision_roles --admin-url "$env:DATABASE_URL" --db uc4_prod --phase grants
   ```
   When converting a pre-existing database whose objects were created by another owner, add `--transfer-ownership` with the provisioning admin URL.
4. **Run the FastAPI application strictly as `uc4_app`**:
   ```powershell
   $env:APP_ENV = "production"
   $env:AUTH_MODE = "oidc"
   $env:DATABASE_URL = "postgresql+psycopg://uc4_app:<APP_PASSWORD>@<HOST>:5432/uc4_prod?sslmode=verify-full&sslrootcert=/etc/ssl/certs/postgres-ca.crt"
   uvicorn api.main:app --host 0.0.0.0 --port 8000
   ```
5. **Verify inspection queries using `uc4_readonly`**:
   - Connect using `uc4_readonly` and confirm `SELECT count(*) FROM audit.log` succeeds while `INSERT` / `DELETE` / DDL fail with `permission denied`.

---

## 3. Row-Level Security (RLS) Assessment

- Every HTTP API list, summary, and detail endpoint enforces principal category scoping inside parameterized SQL `WHERE` / `EXISTS` predicates (`infra/scoping.py`, Stage 1), and all notification receipts are keyed by authenticated `recipient_actor_id` (Stage 2.1).
- Because FastAPI shares one PostgreSQL connection pool under `uc4_app` rather than creating per-user database logins, enabling RLS tied solely to `current_user` would not separate application categories or actors unless every transaction set custom session GUCs.
- Indiscriminate RLS is therefore not enabled in Batch 2; instead, **both `uc4_app` and `uc4_readonly` have `NOBYPASSRLS`** so per-transaction tenant/category RLS policies can be layered without role changes in a future multi-tenant phase if needed.

---

## 4. Mandatory TLS Configuration (`staging` & `production`)

When `APP_ENV` is `staging` or `production`, `validate_database_url()` and `infra/db.get_engine()` enforce all of the following **before startup or engine creation**:

- **`sslmode=verify-full` is mandatory** in `DATABASE_URL` (for example `?sslmode=verify-full&sslrootcert=/path/to/ca.crt`).
- **`disable`, `allow`, `prefer`, `require`, and `verify-ca` are rejected** because none of them guarantee both certificate chain validation and server hostname verification.
- **Trusted CA certificate configuration is mandatory** via one of:
  1. `sslrootcert=<path-to-ca-pem>` query parameter in `DATABASE_URL`,
  2. `DB_SSLROOTCERT=<path-to-ca-pem>` application setting,
  3. `PGSSLROOTCERT=<path-to-ca-pem>` standard PostgreSQL environment variable, or
  4. `sslrootcert=system` (libpq/PostgreSQL 16+ system trust store).
- Non-existent or unreadable CA files fail startup immediately with `AuthConfigError`.
- Startup error messages **never** log credentials, raw `DATABASE_URL` strings, or certificate contents.

### Certificate & Operational Requirements

- **CA certificate provisioning:** Mount the managed PostgreSQL provider root/intermediate CA bundle as a read-only file (`0444`) inside the API runtime container or host (outside Git), referenced by `sslrootcert` / `DB_SSLROOTCERT`.
- **Server certificate & SAN requirements:** PostgreSQL's server certificate must be signed by that trusted CA and include the exact database connection hostname (or IP) in its X.509 **Subject Alternative Name (SAN)** extension (`DNS:<pg-hostname>` or `IP:<pg-ip>`). Certificates lacking matching SANs or carrying only Common Name fail `verify-full`.
- **Certificate rotation:** Combine old + new CA certificates into the mounted CA bundle prior to server certificate swap, rotate the server cert cleanly, reload PostgreSQL (`pg_reload_conf()`), and remove the retired CA after all nodes use the new chain.
- **Connection verification & failure behavior:** On wrong CA, expired server cert, or hostname mismatch, `psycopg` aborts the TLS handshake before sending credentials, and `/api/ready` fails closed with HTTP `503` without exposing DSNs, business metrics, or certificate details.

---

## 5. Backup, Recovery, and Audit Verification Runbook

See [Operational Security Guide & Runbooks — PostgreSQL Backup and Recovery](operational-security.md#3-postgresql-backup-and-recovery-runbook) for the documented logical/PITR backup strategy, KMS encryption separation, WAL archiving, ordered restore steps (`uc4_migrator`), post-restore `audit.verify_chain()` and Migration 019 trigger verification (`uc4_readonly`), and quarterly isolated restore drill requirements.
