# 44. Redis on kind: Valkey through its chart, with a password

- Date: 2026-11-11
- Status: Accepted

The user's choice. Redis held no password in the lab, so anything in the namespace could read the OIDC refresh
cache (sealed, but its keys and timing) and reset rate limits. No free Redis chart is left (Bitnami's images became
paid in 2025); Valkey, the open-source fork the clouds now run as managed Redis, has an official chart. Compose keeps
`redis:7`: the same protocol, so the app is unchanged (a different engine than the lab, accepted). The password is
OpenBao's like the rest; the clients get it in `REDIS_URL` from their own Secret (`redis-url`), Valkey from
`redis-auth`, so no pod gets the bare password it doesn't need. Named `valkey`, not `redis`: a Helm Service with the
base's name would have collided with it during the switch.
