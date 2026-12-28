# Parallel Development Workflow (Phase 3-I)

Authoritative coordination protocol for concurrent backend (`Promothesh/mvp1`) and frontend (`Indrani/mvp1`) development on `https://github.com/ArunimaX/Dynamic-Pricing`.

GitHub is the single authoritative shared development history. No automatic bidirectional branch synchronization is assumed or implied.

## Branch Ownership

| Branch | Owner | Primary Directories & Scope |
|---|---|---|
| `Promothesh/mvp1` | Promothesh Chatterjee | `agents/`, `engines/`, `contracts/`, `infra/`, `db/`, `api/`, `policy/`, `mockworld/`, backend `scripts/`, backend `tests/`, real-world ML engineering |
| `Indrani/mvp1` | Indrani Dutta | `ui/cockpit/`, React components, TypeScript API consumers, visual design, UI state handling, browser tests, accessibility |
| `main` | Protected release branch | Receives reviewed, CI-verified integrations only (never direct push from feature work) |
| `arunima/mvp-v1` | Legacy integration branch | Frozen/historical reference unless explicitly authorized |

### Shared Changes

Changes touching both backend contracts and frontend consumers (e.g., `api/main.py`, `contracts/`, `.github/workflows/ci.yml`, `scripts/` shared launchers) must be coordinated explicitly via an API handoff note before integration.

### Non-Negotiable Git Rules

- Never force-push (`git push --force`, `git push --force-with-lease`) to shared branches.
- Never rebase or rewrite published collaborator history.
- Never run `git reset --hard`, `git clean -fd`, `git add .`, or `git add -A`.
- Never commit `.env`, raw datasets, credentials, tokens, virtual environments, `node_modules`, caches, or protected personal files (e.g., `docs/assumptions.md`).
- Never modify already-applied database migrations; always add a new numbered forward migration.

## Required Backend-to-Frontend API Handoff Format

Whenever a backend commit changes or adds an API contract consumed by `ui/cockpit/`:

- **Backend commit SHA:** `<full 40-char immutable SHA>`
- **Migration version:** `<latest NNN_*.sql>`
- **Endpoint:** `/api/...`
- **HTTP method:** `GET` | `POST`
- **Query parameters:** `<name, type, default, bounds>`
- **Request contract:** `<Pydantic model / JSON fields / validation rules>`
- **Response contract:** `<JSON fields, types, nullable fields, backward compatibility>`
- **Data classification:** `ESTIMATE` | `FACT` | `SYNTHETIC_DEMO` | `REAL_DATA_RESEARCH`
- **Error codes:** `<403, 404, 409 (reason_codes, requires_regeneration), 422>`
- **Authentication expectations:** `public` | `AUTH_MODE=demo (X-UC4-Demo-Principal)` | `AUTH_MODE=deny`
- **Example sanitized response:** `<JSON snippet without secrets/PII>`
- **Compatibility notes:** `<behavior on historical rows / v1 snapshots>`
- **Associated frontend component:** `ui/cockpit/src/...`
- **Integration test evidence:** `<pytest file/test name + CI run SHA>`

## Integrating Backend Updates into `Indrani/mvp1`

To bring reviewed backend updates (including the updated `.github/workflows/ci.yml` trigger for `Indrani/mvp1` and the Ridge fix) into Indrani's branch **without** discarding her ongoing frontend work:

1. Ensure `Indrani/mvp1` has a clean working tree (commit or preserve local work first).
2. Fetch latest remote refs:
   ```bash
   git fetch origin
   ```
3. Verify incoming commits from `origin/Promothesh/mvp1`:
   ```bash
   git log --oneline HEAD..origin/Promothesh/mvp1
   git diff --stat HEAD...origin/Promothesh/mvp1
   ```
4. Merge via an ordinary reviewed merge commit (never rebase published history, never force-push):
   ```bash
   git merge --no-ff origin/Promothesh/mvp1
   ```
5. Resolve any conflict explicitly (backend files defer to `Promothesh/mvp1`; `ui/cockpit/` visual design defers to `Indrani/mvp1`; verify shared contract files together).
6. Run verification checks before pushing:
   - Backend: `python -m pytest -q` (against disposable PostgreSQL 16)
   - Frontend: `cd ui/cockpit && npm ci --no-audit --no-fund && npx --no-install tsc --noEmit && npm run build`
7. Push normally to `origin/Indrani/mvp1` and confirm the hosted GitHub Actions run passes for the resulting SHA.

## Integrating Reviewed Frontend Snapshots into `Promothesh/mvp1`

1. Pin an **exact immutable commit SHA** (never merge a moving branch head blindly).
2. Inspect all changed files in a detached temporary worktree before merging.
3. Verify backend invariants (provenance semantics, DB immutability, API compatibility, no weakened tests, no agent-to-agent imports).
4. Integrate via `--ff-only` when linear, or a reviewed `--no-ff` merge commit when diverged, preserving every original collaborator commit and attribution.
5. Verify protected files, full backend suite, migrations, and frontend build before pushing `origin/Promothesh/mvp1`.
