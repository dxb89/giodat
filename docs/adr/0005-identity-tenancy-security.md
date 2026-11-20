# 5. Identity, tenancy, security

- Date: 2026-11-01
- Status: Accepted; dev header auth later also needs `ALLOW_INSECURE_DEV_HEADERS`

- **JWT** (JWKS/RS256 in prod; HS256 dev secret in compose); algorithms pinned. Dev header auth
  only with `AUTH_MODE=dev-headers`.
- **JIT-provisioned `tenants`/`users`** mirror (IdP stays source of truth); suspension/deactivation
  enforced per request with a 30 s cache.
- **Redis token-bucket rate limiting** (atomic Lua, Redis server time), per user and per tenant,
  per route group, scaled by tenant `rate_multiplier`; fails open by default.
- **Downloads from a separate origin** (`files-proxy` / CDN on a separate registrable domain)
  with `Content-Disposition: attachment`, nosniff, CSP sandbox.
- **Postgres access re-check on every search/ask result** (index lag can't leak deleted/revoked files).
- Quota as an O(1) counter on the tenant row.
