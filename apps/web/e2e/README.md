# Browser end-to-end tests (Playwright)

These drive the real web app in Chromium, Firefox and WebKit against the full
stack: Next.js → API → SeaweedFS → Kafka → ClamAV → extraction → Elasticsearch.
They cover what the Python e2e tests (`tests/e2e`, API only) can't: the upload
widget, Web Worker hashing, browser → storage uploads (CORS, presigned POST),
downloads from the separate origin, and the pages themselves.

```bash
docker compose up -d --build              # repo root; first start: ClamAV takes a few minutes
cd apps/web
npx playwright install --with-deps chromium   # once
npm run e2e                               # Chromium
npm run e2e:all                           # Chromium, Firefox, WebKit
npm run e2e:ui                            # interactive runner (watch, time-travel debugging)
npx playwright show-report                # HTML report; failures keep trace, video, screenshot
```

| Spec | Covers |
|---|---|
| `upload-search-ask.spec.ts` | upload → ready → listed → search (highlight) → download (bytes, filename, origin) → ask (answer + citation link) → delete; multi-file upload + facets |
| `upload-errors.spec.ts` | server rejection (type mismatch), malware (EICAR), client-side type check, duplicate detection, retry after a storage 503, cancel mid-upload |
| `versions.spec.ts` | new version from the file page, search follows the current version, restore, stale-tab conflict (If-Match) and "Upload anyway" |
| `session.spec.ts` | login expires mid-upload: page stays, upload pauses, sign-in popup, upload resumes |
| `sharing.spec.ts` | two users, two browser contexts: share as viewer, Shared with me, search, viewer restrictions, revoke; no cross-tenant sharing |

## How they stay independent

- Every test signs in through the **dev login form** as a new user in a new
  tenant. The web app needs `ALLOW_DEV_LOGIN=true` (compose sets it).
- Documents contain a random word (`uniqueWord()`), so search and ask only
  ever match this test's files. Tests run in parallel and never clean up.
- Pipeline waits are bounded (`PIPELINE_TIMEOUT`, 120 s). They fail as soon as
  an upload row turns red, with the row's message in the failure.
- Storage failures are simulated with `page.route()` on the storage origin,
  so retry and cancel are tested without breaking the stack.

## Environment

| Variable | Default |
|---|---|
| `WEB_URL` | `http://localhost:3001` |
| `E2E_API_URL` | `http://localhost:8000` (only for the reachability check) |
| `E2E_STORAGE_ORIGIN` | `http://localhost:8333` (origin of the presigned upload URLs) |

The ask test works with either backend. Without `ANTHROPIC_API_KEY`, the
extractive fallback quotes the matching sentence. With a key, it asserts on
the cited source, not on exact wording.
