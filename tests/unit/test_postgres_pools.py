"""PostgresRepo's connections: the read pool (DATABASE_READ_URL) and the statement timeout behind PgBouncer.
Postgres only (pgfixture): what's tested is where a query goes, which the memory repo doesn't have."""
import time
import uuid
from urllib.parse import urlparse, urlunparse

import pytest

from giodat.domain import AuditEvent
from giodat.migrate import DEFAULT_DIR, Migrator, connect_factory, discover


@pytest.fixture
def other_db(pg_dsn, pg_app_dsn):
    """A second migrated database (owner DSN, app-login DSN): stands in for a replica with different contents."""
    import psycopg
    from psycopg import sql
    name = f"replica_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    owner = urlunparse(urlparse(pg_dsn)._replace(path="/" + name))
    Migrator(connect_factory(owner), discover(DEFAULT_DIR)).migrate()
    yield owner, urlunparse(urlparse(pg_app_dsn)._replace(path="/" + name))
    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


def test_lag_tolerant_reads_go_to_the_read_url_and_everything_else_to_the_primary(pg_repo, pg_app_dsn, other_db):
    import psycopg

    from giodat.adapters.postgres import PostgresRepo
    owner, app = other_db
    now = time.time()
    with psycopg.connect(owner, autocommit=True) as conn:       # only the "replica" has these
        conn.execute("INSERT INTO tenants (tenant_id, name, plan, quota_bytes, status, rate_multiplier, used_bytes, "
                     "created_at, updated_at) VALUES ('acme', 'Acme', 'free', 1000, 'active', 1, 42, 1, 1)")
        conn.execute("INSERT INTO audit_events (tenant_id, actor_id, action, created_at) "
                     "VALUES ('acme', 'replica', 'search', %s)", (now,))
        conn.execute("INSERT INTO tenant_usage_daily (tenant_id, day, searches) VALUES ('acme', '2026-11-01', 7)")
    repo = PostgresRepo(pg_app_dsn, max_size=2, read_dsn=app)
    try:
        repo.add_audit(AuditEvent(tenant_id="acme", actor_id="primary", action="search", created_at=now))  # a write
        assert [e.actor_id for e in repo.list_audit("acme")] == ["replica"]       # the audit reader: the replica
        assert repo.tenant_stats("acme")["storage_bytes"] == 42                   # tenant stats: the replica
        assert [u.searches for u in repo.list_usage("acme", "2026-11-01", "2026-11-30")] == [7]  # usage: the replica
        assert repo.get_tenant("acme") is None                                    # anything else: the primary
    finally:
        repo.close()
    assert [e.actor_id for e in pg_repo.list_audit("acme")] == ["primary"]       # the write went to the primary


def test_without_a_per_connection_timeout_the_login_roles_timeout_applies(pg_app_dsn, other_db):
    # behind PgBouncer the app sends no `options` (it refuses them); the login role carries the timeout instead
    import psycopg
    from psycopg import sql

    from giodat.adapters.postgres import PostgresRepo
    owner, app = other_db
    login, db = urlparse(app).username, urlparse(app).path.lstrip("/")
    with psycopg.connect(owner, autocommit=True) as conn:       # scoped to this database: no other test sees it
        conn.execute(sql.SQL("ALTER ROLE {} IN DATABASE {} SET statement_timeout = '1234ms'")
                     .format(sql.Identifier(login), sql.Identifier(db)))
    for per_connection, expected in ((0, "1234ms"), (5000, "5s")):
        repo = PostgresRepo(app, max_size=1, statement_timeout_ms=per_connection)
        try:
            with repo.pool.connection() as conn:
                assert conn.execute("SHOW statement_timeout").fetchone() == (expected,)
        finally:
            repo.close()


def test_a_dead_read_url_fails_its_own_check_and_not_the_primarys(pg_app_dsn):
    from giodat.adapters.postgres import PostgresRepo
    dead = urlunparse(urlparse(pg_app_dsn)._replace(netloc="giodat:x@127.0.0.1:1"))   # nothing listens on port 1
    repo = PostgresRepo(pg_app_dsn, max_size=1, pool_timeout_s=1, read_dsn=dead)
    try:
        repo.ping(1.0)
        from psycopg_pool import PoolTimeout
        with pytest.raises(PoolTimeout):        # no connection within the timeout: readiness reports it
            repo.ping_read(1.0)
    finally:
        repo.close()
