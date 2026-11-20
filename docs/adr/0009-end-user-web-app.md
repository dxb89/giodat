# 9. End-user web app

- Date: 2026-11-01
- Status: Accepted

- **Separate app from the admin console** (`apps/web`, :3001), with shared code in an npm workspace
  package (`packages/shared`) rather than copy-paste. Different audiences, auth scopes and
  release cadence. Both Next apps build from the repo root context.
- **Upload engine is framework-free TypeScript** (`UploadQueue`), so the state machine (retries,
  re-sign on 403, resume, conflicts) is unit-tested without a browser; React only subscribes.
- **Bytes bypass Next.js**: browser → storage on presigned POST/PUT. Next.js server actions only
  sign and complete. Storage CORS and the CSP `connect-src` must name the storage origin.
- **Hash first (Web Worker)**: the SHA-256 gives dedupe ("already uploaded" before sending a byte)
  and the server-side checksum check. Idempotency uses a separate per-item key, reused on retries.
- **Batched polling over SSE/websockets** for status: one `GET /v1/uploads?ids=` per tick with
  back-off. Simple, cacheable and stateless; push can come later.
- **`reason_code`** added to versions so UI messages don't parse English `reason` strings.
- **Cancel** is explicit (abort multipart + delete object + release quota) rather than waiting for
  the expiry sweep, so quota frees immediately.
