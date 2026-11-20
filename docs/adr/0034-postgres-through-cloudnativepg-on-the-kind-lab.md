# 34. Postgres through CloudNativePG on the kind lab

- Date: 2026-11-11
- Status: Accepted; backups done by 40 and 51

With the user (the agreed operators, one at a time): a primary and a streaming replica, promoted by the operator,
instead of one StatefulSet. The overlay makes the `postgres` Service a name for CNPG's `giodat-pg-rw` (a DNS alias for a Service whose stable IP always leads to the primary), so
connection strings stay; `migrate` keeps running as the owner (CNPG's superuser access: migration 011 creates
`giodat_app`), the services keep their own login. The lab's database started over (stack-test data; the user
agreed) rather than a dump and restore. Learned: a graceful delete of the primary waits for its clients up to
`smartShutdownTimeout` (180 s) before the replica takes over; a crash fails over in about 20 s. Backups next.
