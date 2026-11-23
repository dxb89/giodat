"""The database's roles, as a DBA sets them up: run once per deploy, as a superuser, before `migrate`.

- the schema owner (`giodat_owner`): logs in for `migrate`, owns schema `public` and everything in it, and is no
  superuser: a hole in one of its SECURITY DEFINER functions stays inside the schema (no COPY PROGRAM, no server
  files). It may create roles (migrations 008 and 011 do, 012 drops one): in Postgres 16 that can't make a superuser
  or touch roles others made, and it inherits the roles it creates (`createrole_self_grant`), so it can drop them.
- `giodat_app` (NOLOGIN): the services' rights; migration 011 grants them, so it exists before the migrations run.
- the services' login (`giodat`), a member of giodat_app, with its statement timeout (PgBouncer can't send one).
- everything a superuser created in `public` (every release before this one migrated as `postgres`) moves to the
  owner, so the owner's next migration may change it.

Idempotent: what exists is kept. A password is set only when its login is created; rotating one is the RUNBOOK's
("Rotating credentials"), never a side effect of a deploy.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from psycopg import Connection

APP_ROLE = "giodat_app"

# Moves what a superuser left in `public` to the owner. Runs server-side from catalog names (%I, regclass,
# regprocedure): no name reaches the SQL text from outside. A sequence that belongs to a column moves with its table
# (Postgres refuses to move it alone); indexes follow their tables.
_MOVE = """
DO $$
DECLARE
  o text := current_setting('giodat.owner');
  r record;
BEGIN
  EXECUTE format('ALTER SCHEMA public OWNER TO %I', o);
  FOR r IN SELECT c.oid::regclass AS rel, c.relkind FROM pg_class c
           WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
             AND c.relowner <> o::regrole
             AND NOT (c.relkind = 'S' AND EXISTS (SELECT FROM pg_depend d WHERE d.classid = 'pg_class'::regclass
                                                     AND d.objid = c.oid AND d.deptype IN ('a', 'i')))
  LOOP
    EXECUTE format('ALTER %s %s OWNER TO %I',
                   CASE r.relkind WHEN 'v' THEN 'VIEW' WHEN 'm' THEN 'MATERIALIZED VIEW' WHEN 'f' THEN 'FOREIGN TABLE'
                                  WHEN 'S' THEN 'SEQUENCE' ELSE 'TABLE' END, r.rel, o);
  END LOOP;
  FOR r IN SELECT p.oid::regprocedure AS fn FROM pg_proc p
           WHERE p.pronamespace = 'public'::regnamespace AND p.proowner <> o::regrole
  LOOP
    EXECUTE format('ALTER ROUTINE %s OWNER TO %I', r.fn, o);
  END LOOP;
END $$"""

_NOT_OWNED = """
SELECT (SELECT count(*) FROM pg_class WHERE relnamespace = 'public'::regnamespace
          AND relkind IN ('r', 'p', 'v', 'm', 'f', 'S') AND relowner <> %(o)s::regrole)
     + (SELECT count(*) FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND proowner <> %(o)s::regrole)"""


def _role_exists(conn: Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (name,)).fetchone() is not None


def provision(conn: Connection, *, owner: str, owner_password: str, app_login: str | None = None,
              app_password: str | None = None, statement_timeout_ms: int = 5000) -> int:
    """Set up the roles and hand `public` to the owner (module docstring). `conn`: a superuser's, autocommit.
    Returns how many objects moved to the owner."""
    from psycopg import sql
    row = conn.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user").fetchone()
    if not (row and row[0]):
        raise PermissionError("db-roles needs a superuser connection (it creates roles and moves ownership)")
    rights = sql.SQL("LOGIN NOSUPERUSER NOCREATEDB CREATEROLE NOREPLICATION NOBYPASSRLS")
    with conn.transaction():
        if _role_exists(conn, owner):
            conn.execute(sql.SQL("ALTER ROLE {} {}").format(sql.Identifier(owner), rights))
        else:
            conn.execute(sql.SQL("CREATE ROLE {} {} PASSWORD {}").format(
                sql.Identifier(owner), rights, sql.Literal(owner_password)))
        conn.execute(sql.SQL("ALTER ROLE {} SET createrole_self_grant = 'set, inherit'").format(sql.Identifier(owner)))
        if not _role_exists(conn, APP_ROLE):
            conn.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(APP_ROLE)))
        if app_login:
            if not _role_exists(conn, app_login):
                if not app_password:
                    raise ValueError(f"{app_login}: a new login needs a password")
                conn.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(app_login), sql.Literal(app_password)))
            conn.execute(sql.SQL("GRANT {} TO {}").format(sql.Identifier(APP_ROLE), sql.Identifier(app_login)))
            # the timeout lives on the login: behind PgBouncer the app can't send it per connection
            conn.execute(sql.SQL("ALTER ROLE {} SET statement_timeout = {}").format(
                sql.Identifier(app_login), sql.Literal(f"{statement_timeout_ms}ms")))
        moving = conn.execute(_NOT_OWNED, {"o": owner}).fetchone()
        conn.execute("SELECT set_config('giodat.owner', %s, true)", (owner,))
        conn.execute(_MOVE)
    return int(moving[0]) if moving else 0
