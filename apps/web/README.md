# apps/web — end-user app

Next.js 16 (App Router) front end for uploading, browsing, sharing, searching
and asking questions about documents. Port **3001**. Shares code with
`apps/admin-web` via `@giodat/shared` (HTTP client, formatting, types and
the framework-free upload engine).

## Run locally

```bash
npm install                          # from the repo root (workspaces)
cp apps/web/.env.example apps/web/.env.local
npm run dev -w apps/web              # http://localhost:3001
```

The API (`make up` or `python -m giodat api`) must be on `API_URL`. With
`ALLOW_DEV_LOGIN=true` the login page offers a dev form that mints a JWT signed
with `DEV_JWT_SECRET` (must match the API's).

## How it's put together

- **Tokens never reach the browser.** Pages are server components and all
  mutations are server actions (`app/actions.ts`) that call the API with the
  session's bearer token. `/api/auth/session` is blocked in the proxy (`proxy.ts`).
- **File bytes never pass through Next.js.** The browser asks a server action
  for upload instructions, then sends bytes straight to object storage with a
  presigned POST (small files) or presigned multipart PUTs (large files).
  `STORAGE_ORIGIN` must be in the CSP `connect-src` and in the bucket's CORS.
- **Downloads** go to `DOWNLOAD_ORIGIN` (a separate origin) with
  `Content-Disposition: attachment`, so uploaded HTML/SVG can never run as us.

## Upload engine (`packages/shared/src/upload`)

`UploadQueue` is a plain TypeScript state machine, unit-tested with a fake
server and transport (`npm test -w packages/shared`):

```
queued → hashing → starting → uploading → completing → processing → ready
                       ↘ duplicate        ↘ failed / canceled      ↘ rejected
                       ↘ conflict (new version with stale If-Match)
```

- SHA-256 runs in a Web Worker (`lib/hash.worker.ts`), Web Crypto up to 64 MB
  then incremental `hash-wasm`.
- Each queued file has one idempotency key, reused across retries, so a retried
  init never creates a second file. The hash lets the server spot an identical
  re-upload, which is reported as "Already uploaded".
- Multipart parts upload in parallel (4 per file, 3 files at a time), each with
  exponential back-off; an expired presign (403) is re-signed, not failed.
- Progress for an in-flight multipart upload is kept in IndexedDB for 24 h, so
  re-adding the same file after a reload resumes from the server's state. Even
  without that record, the API resumes your own unfinished upload of the same
  file (same name and hash) instead of starting a second one.
- **An expired login pauses uploads instead of failing them.** Upload server
  actions return `session_expired` rather than redirecting (a redirect would
  navigate away and lose the picked files). The widget shows "Sign in again",
  which opens the login in a popup; `/signed-in` tells the page, and uploads
  continue. SSO access tokens are refreshed automatically before they expire.
- Status is polled in one batched `GET /v1/uploads?ids=…` with back-off.
- Rejections show a human message from the API's `reason_code`.

## Pages

| Route | What |
|---|---|
| `/files` | Upload widget (drag/drop incl. folders, paste, picker) + my files with filter/sort/pagination |
| `/shared` | Files shared with me |
| `/files/[id]` | Status, download, upload new version (If-Match), versions (restore/delete), sharing, activity, delete |
| `/search` | Hybrid search with type/owner facets, scope and date filters, highlighted snippets |
| `/ask` | Ask-your-documents with citation chips linking to the cited page (waits up to `ASK_TIMEOUT_MS`, default 45 s: keep it above the API's `LLM_TIMEOUT_S`) |

## Not verified in this sandbox

`next build` (no npm registry here); TS/TSX files were syntax-checked only.
The shared upload engine is fully type-checked and unit-tested.
