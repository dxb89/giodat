# Giodat admin console (Next.js)

Web UI for tenant admins (usage, users, audit log) and platform operators
(all tenants: plans, quotas, rate limits, retention, suspension, usage).

## Run

Compose runs this app twice (see the root README, "Admin console and admin API"):
the **tenant console** at http://localhost:3000 on the public API, and the
**operator console** at http://localhost:3002 on `api-internal`, the only API
with platform routes. The kind dev stack runs it twice the same way (`admin-web`, `operator-web`),
reached through port-forwards on the same ports (`deploy/terraform/SETUP.md`, "Daily use"). With the whole stack (`docker compose up -d --build` from
the repo root), use the development login: `tenant_admin` on :3000,
`platform_admin` on :3002. On localhost both share cookies, so signing in to
one signs you out of the other; use a second browser profile to keep both open.
The Playwright suite uses `ADMIN_URL` (default :3000) and `OPERATOR_URL` (:3002).

Standalone:

```bash
cp .env.example .env.local   # set AUTH_SECRET, API_URL
npm install
npm run dev                  # http://localhost:3000
npm test                     # unit tests for lib/ (node:test via tsx)
npm run typecheck
npm run lint                 # from the repo root: ESLint for all workspaces
npm run gen:api              # regenerate lib/openapi.d.ts from the API's OpenAPI schema
```

## How it fits together

- **Auth:** Auth.js v5. Production uses your OIDC provider (`OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`), and its access token is forwarded to the API, which verifies it. In development, a form mints HS256 tokens with the API's dev secret (`ALLOW_DEV_LOGIN=true`; a production build also needs `DEV_LOGIN_IN_PRODUCTION_BUILD=true`, which compose sets for the local stack only). SSO access tokens are refreshed quietly within the session (8 hours, or `SESSION_MAX_AGE_S` if shorter; the operator console uses 2 hours). That's a hard limit counted from sign-in: Auth.js renews a session's expiry on every request, so `jwt` in `auth.ts` ends it via `withinSessionLimit` (`OIDC_SCOPE`, whose default includes `offline_access`), as in the user app; after any new sign-in the admin returns to the page they were on.
- **The token never reaches browser JavaScript:**
  - Pages are server components and mutations are server actions; both call the API server-side (`lib/api.ts`, guarded by `server-only`).
  - The session cookie is httpOnly.
  - `middleware.ts` blocks `/api/auth/session`.
- **The API is the authority.** Menus use the `/v1/me` flags, but every route is re-authorised by the API (`403` renders a notice).
- **API instance:** point `API_URL` at the **internal** API instance (`PLATFORM_API_ENABLED=true`). The public API doesn't serve `/v1/platform/*`.

## Pages

| Path | Role | What |
|---|---|---|
| `/usage` | tenant_admin | quota, storage, activity and LLM-token charts (7/30/90 days) |
| `/users` | tenant_admin | search, deactivate/activate, purge (typed confirmation) |
| `/audit` | tenant_admin | filterable, paginated audit log |
| `/platform` | platform_admin | all-tenant usage, tenant list |
| `/platform/[tenantId]` | platform_admin | tenant detail, usage, settings form, suspend/reactivate |

## Not yet done

- OIDC token refresh: when the access token expires, the user is sent back to `/login`.
- Component and E2E tests (Playwright); only `lib/` is unit-tested.
- Not yet built or type-checked against real `next`/`react` packages (written without registry access).
