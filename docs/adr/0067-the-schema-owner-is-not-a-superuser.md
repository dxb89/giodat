# 67. The schema owner is not a superuser

- Date: 2026-11-24
- Status: Accepted

`migrate` connected as `postgres`, a superuser, so every object it made, including the audit log's `SECURITY
DEFINER` functions, was a superuser's. A hole in one of those functions (2026-11-23 found and fixed one: the app
role could run its own SQL through a temp table, migration 026) then reached everything a superuser can: `COPY ...
PROGRAM` on the server, its files, every database in the cluster. Common practice: the application's schema is owned
by a role that is not a superuser (managed Postgres doesn't hand one out at all), and a DBA or provisioning step makes
the roles.

- **`python -m giodat db-roles`** (`giodat/db_roles.py`) is that step: run as a superuser before `migrate`, it makes
  `giodat_owner` (LOGIN, CREATEROLE, nothing else), `giodat_app` (NOLOGIN) and the services' login in it with its
  statement timeout, and moves everything in schema `public` to the owner (every earlier release migrated as
  `postgres`). Idempotent; it sets a password only when it creates the login, so a rotation stays the RUNBOOK's.
  Compose runs it as `init-db-roles`; kind as the `migrate` Job's init container (same pod, so no new Argo wave);
  the old `db-login` Job is gone.
- **CREATEROLE** because migrations 008 and 011 create roles and 012 drops one. In Postgres 16 a CREATEROLE role
  can't make a superuser or alter roles others made; `createrole_self_grant = 'set, inherit'` lets it drop the ones
  it made (without it, 012 left the old role's 145 grants behind).
- **Migration 028** gives the owner its own default privileges for `giodat_app` (default privileges belong to the
  creating role: 011's were `postgres`'s).
- **Tests** migrate as a non-superuser owner, from scratch and from a database `postgres` migrated, so a migration
  that needs a superuser fails the suite.
- The superuser's password is now used only by `db-roles` (and CNPG itself); a further step would be a
  provisioning tool outside the app's deploy (Terraform's Postgres provider, CNPG's managed roles).
