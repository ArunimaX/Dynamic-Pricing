# Backend Authentication Setup (Phase 7B-1)

## 1. Supported Modes

| `APP_ENV` | `AUTH_MODE` | Startup Behaviour |
|---|---|---|
| `development` | `demo` | Allowed — preconfigured `DEMO_PRINCIPALS` via `X-UC4-Demo-Principal` |
| `development` | `deny` | Allowed — all non-health routes return HTTP `403` |
| `development` | `oidc` | Allowed — validates Entra ID Bearer JWT |
| `testing` | `demo` / `deny` / `oidc` | Allowed — controlled test fixtures / mocked JWKS |
| `staging` | `demo` | **Rejected at startup** (`AuthConfigError`) |
| `staging` | `deny` / `oidc` | Allowed |
| `production` | `demo` | **Rejected at startup** (`AuthConfigError`) |
| `production` | `deny` | Allowed (fails closed; protected access denied) |
| `production` | `oidc` | Required for normal use |

Missing `APP_ENV` defaults to `production`; missing `AUTH_MODE` defaults to `deny`.

## 2. Local Demo Setup (No Microsoft Account Required)

```env
APP_ENV=development
AUTH_MODE=demo
```

- Uses `X-UC4-Demo-Principal` matching `DEMO_PRINCIPALS` (`demo.pricing.manager`, `demo.category.director`, `demo.oils.manager`, `demo.viewer`).
- Unknown principals are rejected with HTTP `403`.
- `GET /api/me` returns `auth_mode: "demo"` and `available_demo_principals`.

## 3. Security Testing Setup (`deny` mode)

```env
APP_ENV=testing
AUTH_MODE=deny
```

- Only `GET /api/health` is public. All 62 other routes return HTTP `403`.

## 4. Production OIDC Setup (Manual Entra ID Registration)

1. In **Microsoft Entra admin center** → **App registrations** → **New registration** (single-tenant).
2. Under **Expose an API**:
   - Set **Application ID URI** (e.g. `api://<api-client-id>`) — use as `OIDC_AUDIENCE`.
   - Add delegated scope (e.g. `access_as_user`) — use as `OIDC_REQUIRED_SCOPE`.
3. Under **App roles**, create roles matching `OIDC_ROLE_MAP_JSON` (default: `PricingManager`, `CategoryDirector`, `Viewer`).
4. Configure backend `.env` (never commit secrets):

```env
APP_ENV=production
AUTH_MODE=oidc
OIDC_TENANT_ID=<tenant-guid>
OIDC_CLIENT_ID=<api-client-id>
OIDC_AUDIENCE=api://<api-client-id>
OIDC_ISSUER=https://login.microsoftonline.com/<tenant-guid>/v2.0
OIDC_JWKS_URI=https://login.microsoftonline.com/<tenant-guid>/discovery/v2.0/keys
OIDC_REQUIRED_SCOPE=access_as_user
```

## 5. Frontend Configuration (`ui/cockpit/.env`)

- **Local demo (no Microsoft account needed):** leave `VITE_AUTH_MODE` unset or set `VITE_AUTH_MODE=demo`. The SPA discovers `available_demo_principals` from `GET /api/auth/config` and never instantiates MSAL.
- **Security test (`deny` mode):** backend `AUTH_MODE=deny` displays the **Access restricted** gate and issues zero business API calls.
- **Production Entra ID (`oidc` mode):**

```env
VITE_AUTH_MODE=oidc
VITE_ENTRA_CLIENT_ID=<spa-client-id>
VITE_ENTRA_TENANT_ID=<tenant-guid>
VITE_ENTRA_API_SCOPE=api://<api-client-id>/access_as_user
VITE_API_BASE_URL=https://api.example.com
VITE_ENTRA_REDIRECT_URI=https://cockpit.example.com
```

Add the SPA **Redirect URI** under **App registrations → Authentication → Single-page application**. Tokens use `sessionStorage` via MSAL (OAuth 2.0 Authorization Code + PKCE); no client secrets are placed in frontend config.

## 6. Safe Mode Switching

- Changing `AUTH_MODE` or `APP_ENV` requires restarting the FastAPI process (settings are cached via `@lru_cache`).
- There is **no silent fallback** between `oidc`, `demo`, and `deny`.
- In `oidc` mode, `X-UC4-Demo-Principal` is completely ignored by both frontend and backend.

## 7. Repeatable Four-Role Local Collaboration Demo

To run the full four-role workflow (`demo.employee`, `demo.oils.manager`, `demo.pricing.manager`, `demo.category.director`, `demo.viewer`) locally without Microsoft Entra ID:

```powershell
.\scripts\start_collaboration_demo.ps1
```

This script leaves `.env`, `uc4`, `uc4_demo`, and `uc4_provenance_demo` untouched, ensures `uc4_collaboration_demo` has migrations `001–024` applied and verified, starts FastAPI on `http://127.0.0.1:8000` (`APP_ENV=development`, `AUTH_MODE=demo`), and starts Vite on `http://localhost:5173` (`VITE_AUTH_MODE=demo`). Stop both processes with:

```powershell
.\scripts\start_collaboration_demo.ps1 -Stop
```
