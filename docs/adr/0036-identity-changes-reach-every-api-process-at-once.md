# 36. Identity changes reach every API process at once

- Date: 2026-11-11
- Status: Accepted

Design review item 7 (a), the user's order. Each API process caches identities for `IDENTITY_CACHE_TTL_S` (30 s),
so a tenant suspended through the operator console (`api-internal`) kept working on the public `api` for up to that
long. `IdentityService.invalidate` now also broadcasts the change (port `Invalidations`; Redis pub/sub, the Redis the
rate limits use, else none), and every process drops it from its cache. Degrade, don't fail: a failed publish is
counted (`giodat_identity_broadcast_failed_total`) and logged and never fails the change; a subscriber that loses
Redis retries (it pings when idle and times out on a silent socket, so a dead connection can't hang it), and on
every (re)connect drops its whole cache, since it may have missed messages; a lookup that an invalidation overtook
while it was reading isn't cached; the TTL still
bounds what a lost message leaves. Pub/sub, not a stream: a message is only useful to processes running now (a new
one starts with an empty cache). Proven by a stack test: a suspension through `api-internal` refused by the public
`api` within seconds (it failed on the old image).
