# 7. Observability

- Date: 2026-11-01
- Status: Accepted; `/metrics` moved to its own port by 12

- Dependency-free Prometheus metrics (API `/metrics`, workers `:9100`), Prometheus + alert rules
  in compose, JSON logs, trace ids from `X-Request-Id` propagated through outbox → Kafka → workers.
