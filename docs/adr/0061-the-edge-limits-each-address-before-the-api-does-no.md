# 61. The edge limits each address before the API does; no external load balancer on kind

- Date: 2026-11-18
- Status: Accepted

The user asked whether an API gateway should do rate limiting and authentication, as production usually puts one in
front. The split chosen: the edge does the coarse, cheap part, the app keeps everything that needs the user.
- **At the edge (Traefik middlewares on the public Ingress, deployed with the app):** a rate limit per source address
  (50/s, burst 400) and a cap on requests in flight (200). Above the API's own per-IP limits (1200/min, burst 200),
  so those still decide in ordinary overload; the edge stops floods before an API pod spends a thread on them. No
  body-size limit there: upload bytes never pass the Ingress (presigned, straight to storage), the API refuses bodies
  over 1 MiB before any token check, and Traefik's buffering middleware would hold every response in memory.
  Created in an earlier sync wave than the Ingress that names them (else Traefik drops the routes until they exist).
- **In the app, unchanged:** authentication (pinned JWT checks), per-user and per-tenant limits, tenant isolation and
  roles: they need the user and the tenant, and must hold when a request reaches the API another way (a misrouted
  service, an internal caller, a gateway misconfigured or bypassed) (invariants 3, 4, 8). Token checks at the edge
  as well would mean another gateway (Traefik's open-source edition has no JWT validation): not worth it now.
- **The source address on kind is this machine** (every client comes through kind's NodePort): per address means per
  everything here. Behind a cloud load balancer the client's own address must be kept (externalTrafficPolicy Local
  or the PROXY protocol) for these limits to be per client.
