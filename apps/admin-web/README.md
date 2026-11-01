# searchsvc admin console (Next.js)

Web UI for tenant admins (usage, users, audit log) and platform operators
(all tenants: plans, quotas, rate limits, retention, suspension, usage).

## Run

With the whole stack: `docker compose up -d --build` from the repo root, then
open http://localhost:3000 and use the development login (pick `tenant_admin`
and/or `platform_admin`).

Standalone:

```bash
cp .env.example .env.local   # set AUTH_SECRET, API_URL
npm install
npm run dev                  # http://localhost:3000
npm test                     # unit tests for lib/ (node:test via tsx)
npm run typecheck
npm run gen:api              # regenerate lib/openapi.d.ts from the API's OpenAPI schema
```

## How it fits together

- **Auth:** Auth.js v5. Production uses your OIDC provider (`OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`), and its access token is forwarded to the API, which verifies it. In development, a form mints HS256 tokens with the API's dev secret (`ALLOW_DEV_LOGIN=true`; a production build also needs `DEV_LOGIN_IN_PRODUCTION_BUILD=true`, which compose sets for the local stack only). SSO access tokens are refreshed quietly within the 8-hour session (`OIDC_SCOPE`, whose default includes `offline_access`), as in the user app; after any new sign-in the admin returns to the page they were on.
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
