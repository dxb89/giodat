# 38. The web apps' token refreshes shared through Redis

- Date: 2026-11-11
- Status: Accepted

Design review item 7 (b), the user's order. An IdP that rotates refresh tokens may end the session when one is
presented twice, so refreshes were shared per process and several instances of a web app needed sticky sessions.
Now `refresherFromEnv` shares them through Redis when the app has `REDIS_URL` (and `AUTH_SECRET`): one instance
claims the refresh (`SET NX PX`, its value a random owner id), the others poll for its result, which is kept 60 s for
callers still holding the old token. The claim outlives the refresh (two request timeouts) and the reuse window: it
is released (compare-and-delete, only by its owner) once the result is stored, or at once if the IdP never got the
token; if the result can't be stored, it stays, so nobody presents the rotated-away token (waiters time out with a
retryable error instead of an `invalid_grant` that would sign the user out). Redis holds tokens that could act as
the user, so what it stores is encrypted (AES-GCM, the key it's stored under as associated data, so a copy under
another key doesn't open) with a key derived from the app's own `AUTH_SECRET` (HKDF), and its keys are HMACs of the
refresh token: reading Redis reveals no token and can't confirm one; another app's entries don't open. Accepted: a
claimer that crashes mid-refresh leaves its claim until it expires (about 80 s); meanwhile that user's requests on
other instances wait up to 22 s each and get a retryable error, pages keep working on the old access token; giving up
sooner would risk presenting a token the IDP may have rotated. Degrade, don't fail: a store error falls back to this process alone (a warning), as before; sticky
sessions remain the fallback for that case. The client is node-redis's core (`@redis/client`), one connection per
process, failing fast while Redis is down (no offline queue).
