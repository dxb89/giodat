# 10. Upload robustness fixes (from a code review)

- Date: 2026-11-01
- Status: Accepted; refreshes shared across instances by 38 (Redis); "middleware" is `proxy.ts` since Next 16

- **Dedupe vs resume**: a pending version has no bytes yet, so it must never count as "already
  uploaded". Re-adding your own unfinished upload (same name + hash) resumes it; anything else
  pending is ignored (it expires on its own).
- **Login expiry pauses, never redirects**: a redirect from a server action navigates the page and
  destroys the in-memory File objects. Upload actions return `session_expired`, the queue pauses,
  and the user re-authenticates in a popup. Presigned storage URLs keep working meanwhile, so bytes
  in flight still land; only API calls wait.
- **OIDC refresh with dedupe**: the jwt callback runs twice per request (middleware + handler, the
  handler still seeing the old cookie) and uploads run in parallel. Refreshes are shared per refresh
  token and kept 60 s, because rotating refresh tokens trip reuse detection if presented twice.
- **Status polling covers every file** each tick, in batches of the API's 100-id limit.
