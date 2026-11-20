# 12. Ops hardening (readiness, facets, fan-out, metrics/docs, per-IP limits)

- Date: 2026-11-01
- Status: Accepted

- **Readiness fails only on instance-breaking dependencies.** Postgres is required by default.
  Elasticsearch, Kafka, storage and Redis report "degraded". A shared dependency failing readiness
  would pull every instance out of the load balancer: one broken feature becomes a full outage.
  Checks run in parallel with a timeout and are cached for 2 s; there's no error text, because
  the endpoint is public.
- **Facets recounted against Postgres**: buckets return up to N file ids (terms sub-aggregation),
  and the same visibility check as the results applies. Larger buckets are scaled from the sample
  and flagged approximate. The alternative, computing facets from the access-checked result set,
  would need extra full retrievals per facet (multi-select semantics), so it costs more.
- **Search fan-out on a bounded pool** rather than asyncio. The services are sync (thread pool
  endpoints), so a small executor gives the same latency win without an async rewrite. Bounded so
  a traffic spike queues rather than opening unbounded ES connections.
- **Metrics on an internal port, docs off by default**: secure defaults beat remembering to block
  paths at every edge.
- **Per-IP limits before auth, in the app and at the edge.** The edge (`limit_req`) is cheapest. The
  app guard also covers direct access and is the only place that knows about 401s. The BFF trap:
  web apps call the API from their own servers, so they forward the browser IP and are trusted
  proxies. Otherwise one user's expired tokens would lock out everyone using the web app.
