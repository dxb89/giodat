"""A temporary Postgres for tests, provisioned the first way that works:

1. TEST_DATABASE_URL: an existing server (CI service container); a fresh
   database is created per test session and dropped afterwards.
2. Local Postgres binaries (initdb/pg_ctl on PATH or /usr/lib/postgresql/*/bin):
   a throwaway cluster in a temp dir, tuned for speed (no fsync).
3. testcontainers + Docker: a postgres container (`_TESTCONTAINERS_IMAGE`, pinned).

Without any of them the tests that need Postgres are skipped, unless
GIODAT_REQUIRE_POSTGRES=1 (CI), where that's an error.
"""
from __future__ import annotations

import contextlib
import glob
import os
import shutil
import socket
import subprocess
import uuid
from typing import NoReturn
from urllib.parse import urlparse, urlunparse

import pytest

REQUIRED = os.environ.get("GIODAT_REQUIRE_POSTGRES") == "1"


_TESTCONTAINERS_IMAGE = "postgres:16.15@sha256:f9a7b9ebf6f56201f949db745e47bc423c0f0f8294bafe991cc10bf74b029657"

def unavailable(reason: str) -> NoReturn:
    if REQUIRED:
        pytest.fail(f"Postgres tests required but unavailable: {reason}")
    pytest.skip(f"Postgres unavailable: {reason}")


def _with_db(dsn: str, db: str) -> str:
    u = urlparse(dsn)
    return urlunparse(u._replace(path="/" + db))


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _pg_bin(name: str):
    found = shutil.which(name)
    if found:
        return found
    candidates = sorted(glob.glob(f"/usr/lib/postgresql/*/bin/{name}"))
    return candidates[-1] if candidates else None


def _from_url(url: str):
    import psycopg
    from psycopg import sql
    db = f"giodat_test_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db)))
    try:
        yield _with_db(url, db)
    finally:
        with psycopg.connect(url, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db)))


def _from_binaries(tmp):
    initdb, pg_ctl = _pg_bin("initdb"), _pg_bin("pg_ctl")
    if not (initdb and pg_ctl):
        return None
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return None  # postgres refuses to run as root
    data, port = tmp / "pgdata", _free_port()
    subprocess.run([initdb, "-D", str(data), "--auth=trust", "-U", "postgres", "-E", "UTF8"],
                   check=True, capture_output=True)
    opts = (f"-p {port} -k {tmp} -c listen_addresses=127.0.0.1 -c fsync=off "
            "-c synchronous_commit=off -c full_page_writes=off")
    subprocess.run([pg_ctl, "-D", str(data), "-o", opts, "-l", str(tmp / "pg.log"), "-w", "start"],
                   check=True, capture_output=True)

    def gen():
        try:
            yield from _from_url(f"postgresql://postgres@127.0.0.1:{port}/postgres")
        finally:
            subprocess.run([pg_ctl, "-D", str(data), "-m", "immediate", "stop"], capture_output=True)
    return gen()


def _from_docker():
    try:
        from docker.errors import DockerException
        from testcontainers.postgres import PostgresContainer
    except ImportError:
        return None

    def gen():
        try:  # both ask the daemon: the client when it's made, start() when it runs the container
            pg = PostgresContainer(_TESTCONTAINERS_IMAGE, driver=None).start()
        except DockerException as e:
            unavailable(f"Docker: {e}")
        try:
            yield from _from_url(pg.get_connection_url())
        finally:
            pg.stop()
    return gen()


@pytest.fixture(scope="session")
def pg_dsn(tmp_path_factory):
    try:
        import psycopg  # noqa: F401
    except ImportError:
        unavailable("psycopg is not installed")
    url = os.environ.get("TEST_DATABASE_URL")
    gen = _from_url(url) if url else (_from_binaries(tmp_path_factory.mktemp("pg")) or _from_docker())
    if gen is None:
        unavailable("set TEST_DATABASE_URL, install Postgres binaries, or install testcontainers + Docker")
    dsn = next(gen)
    import psycopg

    from giodat.db_roles import provision
    from giodat.migrate import Migrator, connect_factory, discover
    with psycopg.connect(dsn, autocommit=True) as admin:   # as a deploy does: the roles first, as a superuser
        provision(admin, owner=OWNER_USER, owner_password=OWNER_PASSWORD)
    u = urlparse(dsn)
    owner = urlunparse(u._replace(netloc=f"{OWNER_USER}:{OWNER_PASSWORD}@{u.hostname}:{u.port or 5432}"))
    Migrator(connect_factory(owner), discover()).migrate()  # the real migrations, via the real tool, as the owner
    yield dsn
    gen.close()


APP_USER, APP_PASSWORD = "giodat_test_app", "test-app"
# the schema owner the migrations run as: no superuser (giodat/db_roles.py); a test name, since roles are per cluster
# and TEST_DATABASE_URL may be compose's, whose giodat_owner is the real one
OWNER_USER, OWNER_PASSWORD = "giodat_test_owner", "test-owner"


@pytest.fixture(scope="session")
def pg_app_dsn(pg_dsn):
    """`pg_dsn` as a login in giodat_app (migration 011), the role the services use:
    a query the role isn't granted fails the tests, not production."""
    import psycopg
    with psycopg.connect(pg_dsn, autocommit=True) as admin:
        admin.execute(f"""DO $$ BEGIN
            CREATE ROLE {APP_USER} LOGIN PASSWORD '{APP_PASSWORD}';
            EXCEPTION WHEN duplicate_object THEN NULL; END $$""")  # roles outlive the temp database
        admin.execute(f"GRANT giodat_app TO {APP_USER}")  # every run: a login left by an earlier run keeps working
    u = urlparse(pg_dsn)
    return urlunparse(u._replace(netloc=f"{APP_USER}:{APP_PASSWORD}@{u.hostname}:{u.port or 5432}"))


@pytest.fixture(scope="session")
def pg_pool_repo(pg_app_dsn):
    from giodat.adapters.postgres import PostgresRepo
    repo = PostgresRepo(pg_app_dsn, max_size=8, pool_timeout_s=10, statement_timeout_ms=10_000)
    yield repo
    repo.close()


@pytest.fixture(scope="session")
def pg_admin(pg_dsn):
    """An owner connection for test setup the app role may not do (TRUNCATE)."""
    import psycopg
    with psycopg.connect(pg_dsn, autocommit=True) as conn:
        yield conn


@pytest.fixture
def audit_refused(pg_admin):
    """`with audit_refused():` Postgres refuses the app role's audit writes (as a full disk or a broken partition
    would), so a change that must be audited can't commit without its event."""
    @contextlib.contextmanager
    def refused():
        pg_admin.execute("REVOKE INSERT ON audit_events FROM giodat_app")
        try:
            yield
        finally:
            pg_admin.execute("GRANT INSERT ON audit_events TO giodat_app")
    return refused


@pytest.fixture(scope="session")
def pg_truncate(pg_admin):
    """TRUNCATE of every table except the migration history (built once per session). Partitions are left out:
    truncating their parent empties them, and a test's retention may have dropped one (audit months, 013)."""
    from psycopg import sql
    tables = [r[0] for r in pg_admin.execute(
        "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p') AND NOT c.relispartition "
        "AND c.relname <> 'schema_migrations'"
    ).fetchall()]
    return sql.SQL("TRUNCATE {} RESTART IDENTITY CASCADE").format(sql.SQL(", ").join(map(sql.Identifier, tables)))


@pytest.fixture
def pg_repo(pg_pool_repo, pg_admin, pg_truncate):
    """A PostgresRepo on an empty database (schema kept, data truncated)."""
    pg_admin.execute(pg_truncate)
    # a fresh object per test (sharing the pool), so a test that patches a
    # method on its repo can't leak the patch into the next test
    repo = object.__new__(type(pg_pool_repo))
    repo.__dict__.update(pg_pool_repo.__dict__)
    return repo
