-- The schema owner is no longer the superuser (`db-roles`, 2026-11-24): migrate logs in as giodat_owner. Default
-- privileges belong to the role that creates the objects, so 011's (made by whoever ran it: `postgres` until now)
-- don't cover what the new owner creates. These are the same grants, for the role running this: idempotent, and the
-- same as 011's on a database migrated by the owner from the start.
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO giodat_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT, UPDATE ON SEQUENCES TO giodat_app;
