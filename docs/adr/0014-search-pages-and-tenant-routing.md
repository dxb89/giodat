# 14. Search pages and tenant routing

- Date: 2026-11-02
- Status: Accepted

- **Offset cursor over a fixed window, not `search_after`**: results are RRF-fused from two
  lists, so there's no single sort key to resume from, and fused ranks shift with the depth
  fetched. Every page fuses the same 250 chunks and slices them, so one search's pages never
  repeat or skip results; the price is a cap on how deep a search goes, and a larger first
  query than before (250 instead of 5 × k). The cursor is opaque and bound to the query, mode,
  k and filters (a hash), so the encoding can change later without breaking clients.
- **Routing by tenant is opt-in** (`ES_ROUTE_BY_TENANT`): it only helps with many shards, and
  turning it on for an existing multi-shard index would duplicate and hide chunks, so it comes
  with a reindex procedure (README) and an index mapping that requires routing. Share and delete
  updates aren't routed (they go by file id and don't know the tenant); they stay correct.
