# 47. PgBouncer and a read replica

- Date: 2026-11-11
- Status: Accepted

The design review's item 6, done for practice (the user's choice: kind through CNPG, compose too). Every service
process holds its own pool (DB_POOL_MAX); at scale that's hundreds of Postgres connections. Now the services connect
through PgBouncer in transaction mode: compose runs one (`pgbouncer/`), kind CNPG's Pooler (two pods), the same image
(1.25.1) in both. Measured: 13 service processes share 3 server connections. Two things transaction mode breaks, both
handled: psycopg prepares a statement after its 5th use (PgBouncer 1.21+ keeps them: `max_prepared_statements`), and
the statement timeout the app sent per connection in `options` (PgBouncer refuses `options` outright; told to track
the parameter instead, it connects and silently drops the timeout: both tried). The timeout now lives on the login
role (`ALTER ROLE giodat SET statement_timeout`, where each environment makes the login) and the services send none
(`DB_STATEMENT_TIMEOUT_MS=0`). `migrate` and `db-login` connect to the primary directly: migrate holds a session
advisory lock, which transaction mode can't keep.

Reads that tolerate a replica's lag (the audit log reader, usage, tenant stats) go to `DATABASE_READ_URL`; on kind
CNPG's `-r` Service (any ready instance: never empty while the cluster serves). Nothing that re-reads a write goes
there: the admin lists stay on the primary (an admin reloads them right after a change). Compose leaves it empty
(the primary). Not done: a pooler for the read side, and a fallback when the read URL fails (with `-r` it fails only
when the whole cluster does).
