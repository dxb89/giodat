# 29. The old role dropped without ever failing a migration

- Date: 2026-11-06
- Status: Accepted; its known limit settled by 52

27's contract step, migration 012: every login uses `giodat_app` (compose, the k8s sandbox; nothing in production),
so `searchsvc_app` loses its rights (`DROP OWNED BY`) and then goes (`DROP ROLE`). Roles are per cluster,
privileges per database, and 008 (applied) recreates the role in every new database: so 012 cleans its own
database and drops the role only when no other database still grants it anything. It **never fails a migration**:
another database still granting it rights, or a migrate user without the privilege, leaves a notice (README tells
the DBA what to run). A failed `migrate` blocks a deploy; a leftover role without rights here costs nothing.

Known limit, decided 2026-11-12 (serialised across the cluster: 52): the migrate
lock is per database, so two databases of one cluster migrating at the same
moment could see one drop the role between the other's 008 check and its grants; that run fails and a rerun
passes. Only parallel test runs could do it today (none run in parallel).
