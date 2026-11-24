# 69. Migrations wait seconds for a busy table, and the upgrade drill writes

- Date: 2026-11-24
- Status: Accepted

ADR 59's drill left two gaps (STATUS "kind closer to production", g): `migrate` applying a migration while the old
code serves, and writes. Kind's database already runs this tree's schema and migrations never go back, so a drill
from the previous release's schema needs a database restored to it (a new cluster, the apps pointed at it): heavy
for what it would add. The user's choice (2026-11-24): cover the two concrete risks behind the gap instead.

- **A migration waiting for a busy table no longer stalls the app.** A change to a table waits for its lock while a
  long query or transaction holds it, and Postgres queues every later query on that table behind the waiting
  change: with `lock_timeout` at 60 s that was up to a minute of hung requests (past the clients' 10 s timeouts).
  Common practice for online migrations: a short lock wait, then let go and retry. `migrate` now waits at most 5 s
  for a table (`statement_lock_timeout`), pauses 1 s and tries again, 20 times (about 2 minutes) before the run fails
  ("stayed busy": run again later); each failed try rolled its transaction back, so a retry starts clean. The 60 s
  stays for waiting on another run (the advisory locks), and for `-- migrate: no-transaction` migrations: their
  reason to exist is `CREATE INDEX CONCURRENTLY`, which blocks no query while it waits, and cut short it would leave
  an invalid index that the retry's `IF NOT EXISTS` then skips.
- **The drill writes.** Beside the reader, a second user of the drill's tenant uploads a small file every 10 s
  (presigned, through the storage forward `make kind-e2e` uses), and once an earlier upload is indexed shares it with
  a third user, who must then see it, and takes it back, after which they must not: uploads, completes, ACL changes,
  and the outbox messages the old and new workers consume from each other mid-rollout. Every request must answer as
  expected, and every upload must end `indexed` within 10 minutes of the stop (another final status fails at once).
- **Still not covered:** the old code serving while a migration is applied. Expand-only migrations (invariant 16)
  keep the old code working on the new schema, which the drill checks; the lock waits above keep the applying from
  stalling it. A drill from a restored previous-schema database is the next step if a migration ever needs more.
