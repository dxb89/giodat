# 52. Migrations serialised across the cluster

- Date: 2026-11-12
- Status: Accepted

The user's decision on 29's open question. Advisory locks are scoped to a database (the lock includes the database),
so two databases of one Postgres server never saw each other's migrate lock, and 008/011/012, which create and drop
roles (per server), could race. `migrate` now first takes a second advisory lock in the server's maintenance database
`postgres` (every runner can reach it, whatever its own database), under a key of its own (`CLUSTER_LOCK_KEY`: a
database itself named `postgres` takes both locks, which with one key would wait on itself), then the old
per-database lock as before (an older runner still excludes a newer one). Where the migrate login may not connect to
`postgres` (some managed services), the run logs a warning and goes on with the per-database lock: the old behaviour,
never a failed deploy. Tested deterministically: a holder takes the cluster lock, the migration is seen waiting in
`pg_locks`, nothing is applied until the holder lets go.
