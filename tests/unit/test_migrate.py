"""The migration tool, and the real migrations on a real Postgres (temporary
database; see pgfixture.py). Includes upgrading a database that has data in
the pre-versioning schema (migration 005 moves every file into file_versions)."""
import shutil
import threading
import uuid
from pathlib import Path

import pytest

from giodat.migrate import DEFAULT_DIR, MigrationError, Migrator, connect_factory, discover

REAL = discover(DEFAULT_DIR)


# ------------------------------------------------------------------ discovery (no database)
def write(d: Path, files: dict) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    for name, sql in files.items():
        (d / name).write_text(sql)
    return d


def test_discovers_in_numeric_order(tmp_path):
    d = write(tmp_path, {"010_b.sql": "SELECT 1;", "002_a.sql": "SELECT 1;",
                         "011_c.sql": "-- migrate: no-transaction\nCREATE INDEX CONCURRENTLY x ON t (a);"})
    ms = discover(d)
    assert [(m.version, m.name, m.transactional) for m in ms] == [(2, "a", True), (10, "b", True), (11, "c", False)]
    assert ms[0].checksum != ms[1].checksum or ms[0].sql == ms[1].sql


@pytest.mark.parametrize("files,match", [
    ({"1_a.sql": "x"}, "NNN_name"), ({"001-a.sql": "x"}, "NNN_name"), ({"001_A.sql": "x"}, "NNN_name"),
    ({"001_a.sql": "x", "001_b.sql": "y"}, "two migrations"),
    ({"001_a.sql": "-- migrate: no-transaction\nCREATE INDEX CONCURRENTLY i ON t (a);\n"
                   "CREATE INDEX CONCURRENTLY j ON t (b);"}, "exactly one statement"),
])
def test_rejects_bad_names_and_duplicates(tmp_path, files, match):
    with pytest.raises(MigrationError, match=match):
        discover(write(tmp_path, files))


def test_the_repo_migrations_are_well_formed():
    assert [m.version for m in REAL] == list(range(1, len(REAL) + 1))  # no gaps
    assert all(m.transactional for m in REAL)


# ------------------------------------------------------------------ against Postgres
@pytest.fixture
def fresh_db(pg_dsn):
    """A brand-new empty database on the test server (not the shared, migrated one)."""
    from urllib.parse import urlparse, urlunparse

    import psycopg
    from psycopg import sql
    admin = urlunparse(urlparse(pg_dsn)._replace(path="/postgres"))
    name = f"mig_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    yield urlunparse(urlparse(pg_dsn)._replace(path="/" + name))
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


def q(dsn, sql, params=None):
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as conn:
        return conn.execute(sql, params).fetchall()


def migrator(dsn, migrations=REAL):
    return Migrator(connect_factory(dsn), migrations)


def test_fresh_database_gets_every_migration_once(fresh_db):
    m = migrator(fresh_db)
    assert [s["state"] for s in m.status()] == ["pending"] * len(REAL)
    applied = m.migrate()
    assert applied == [f"{x.version:03d}_{x.name}" for x in REAL]
    assert m.migrate() == []  # idempotent
    assert {s["state"] for s in m.status()} == {"applied"}
    assert q(fresh_db, "SELECT count(*) FROM schema_migrations")[0][0] == len(REAL)
    assert q(fresh_db, "SELECT to_regclass('file_versions') IS NOT NULL")[0][0]


def test_concurrent_runs_apply_each_migration_once(fresh_db):
    results, errors = [], []

    def run():
        try:
            results.append(migrator(fresh_db).migrate())
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
    threads = [threading.Thread(target=run) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert sorted(len(r) for r in results) == [0, 0, 0, len(REAL)]  # one did the work, the rest found it done


def test_failed_migration_rolls_back_completely(fresh_db, tmp_path):
    d = write(tmp_path, {"001_ok.sql": "CREATE TABLE a (id int);",
                         "002_bad.sql": "CREATE TABLE b (id int);\nINSERT INTO a VALUES ('not a number');"})
    with pytest.raises(MigrationError, match="002_bad failed"):
        migrator(fresh_db, discover(d)).migrate()
    assert [r[0] for r in q(fresh_db, "SELECT version FROM schema_migrations")] == [1]
    assert q(fresh_db, "SELECT to_regclass('b') IS NULL")[0][0]  # 002's table is gone too
    # fixed and re-run: picks up where it stopped
    write(d, {"002_bad.sql": "CREATE TABLE b (id int);"})
    assert migrator(fresh_db, discover(d)).migrate() == ["002_bad"]


def test_editing_an_applied_migration_is_refused(fresh_db, tmp_path):
    d = write(tmp_path, {"001_a.sql": "CREATE TABLE a (id int);"})
    migrator(fresh_db, discover(d)).migrate()
    write(d, {"001_a.sql": "CREATE TABLE a (id bigint);"})
    with pytest.raises(MigrationError, match="changed after it was applied"):
        migrator(fresh_db, discover(d)).migrate()
    assert migrator(fresh_db, discover(d)).status()[0]["state"] == "changed"


def test_a_migration_older_than_the_newest_applied_is_refused(fresh_db, tmp_path):
    d = write(tmp_path, {"001_a.sql": "SELECT 1;", "003_c.sql": "SELECT 1;"})
    migrator(fresh_db, discover(d)).migrate()
    write(d, {"002_b.sql": "SELECT 1;"})  # merged from an old branch
    with pytest.raises(MigrationError, match="renumber"):
        migrator(fresh_db, discover(d)).migrate()


def test_no_transaction_migrations(fresh_db, tmp_path):
    d = write(tmp_path, {"001_t.sql": "CREATE TABLE t (a int);",
                         "002_idx.sql": "-- migrate: no-transaction\n"
                                        "CREATE INDEX CONCURRENTLY IF NOT EXISTS t_a ON t (a);"})
    assert migrator(fresh_db, discover(d)).migrate() == ["001_t", "002_idx"]
    assert q(fresh_db, "SELECT count(*) FROM pg_indexes WHERE indexname = 't_a'")[0][0] == 1


def test_newer_releases_migrations_are_tolerated(fresh_db, tmp_path):
    d = write(tmp_path, {"001_a.sql": "SELECT 1;", "002_b.sql": "SELECT 1;"})
    migrator(fresh_db, discover(d)).migrate()
    (d / "002_b.sql").unlink()  # an older release starting against a newer schema (rollback)
    m = migrator(fresh_db, discover(d))
    assert m.migrate() == []
    assert m.status()[-1] == {"version": 2, "name": "b", "state": "unknown"}


# ------------------------------------------------------------------ waiting for a table's lock
# A migration that changes a table waits for its lock, and while it waits Postgres queues every later query on that
# table behind it: an app outage as long as the wait. So a migration gives up a lock wait quickly (releasing the
# queue) and tries again, a few times, before the run fails.
@pytest.fixture
def busy_table(fresh_db, tmp_path):
    """Table `a` migrated, and a session reading it in an open transaction (a long query): its lock blocks a change
    to the table until `release()`."""
    import psycopg
    d = write(tmp_path, {"001_a.sql": "CREATE TABLE a (id int);"})
    migrator(fresh_db, discover(d)).migrate()
    holder = psycopg.connect(fresh_db)
    holder.execute("SELECT * FROM a")   # ACCESS SHARE until the transaction ends
    yield d, holder
    holder.close()


def test_a_migration_waiting_for_a_busy_table_lets_the_queue_go_and_retries_until_it_gets_the_lock(fresh_db,
                                                                                                     busy_table):
    import psycopg
    d, holder = busy_table
    write(d, {"002_b.sql": "ALTER TABLE a ADD COLUMN b int;"})
    pauses, app_reads = [], []

    def pause(s):
        # between attempts the migration holds no lock on the table: an app's read of it answers at once. (While an
        # attempt waits, reads queue behind it for at most statement_lock_timeout: Postgres's own lock_timeout.)
        with psycopg.connect(fresh_db, autocommit=True) as app:
            app.execute("SET lock_timeout = '1s'")
            app_reads.append(app.execute("SELECT count(*) FROM a").fetchone())
        pauses.append(s)
        if len(pauses) == 2:   # then the long query ends
            holder.commit()
    m = Migrator(connect_factory(fresh_db), discover(d), statement_lock_timeout="100ms", lock_pause_s=0.5, sleep=pause)
    assert m.migrate() == ["002_b"]
    assert pauses == [0.5, 0.5] and app_reads == [(0,), (0,)]
    assert q(fresh_db, "SELECT column_name FROM information_schema.columns WHERE table_name = 'a' ORDER BY 1") == \
        [("b",), ("id",)]


def test_a_table_lock_never_granted_fails_the_run_after_its_attempts_and_changes_nothing(fresh_db, busy_table):
    d, _ = busy_table
    write(d, {"002_b.sql": "ALTER TABLE a ADD COLUMN b int;"})
    pauses = []
    m = Migrator(connect_factory(fresh_db), discover(d), statement_lock_timeout="100ms", lock_attempts=3,
                 sleep=pauses.append)
    with pytest.raises(MigrationError, match="002_b.*busy"):
        m.migrate()
    assert len(pauses) == 2
    assert [r[0] for r in q(fresh_db, "SELECT version FROM schema_migrations")] == [1]


def test_a_no_transaction_migration_keeps_the_long_lock_wait(fresh_db, tmp_path):
    # its reason to exist is CREATE INDEX CONCURRENTLY, which blocks no query while it waits; cut short, it would
    # leave an invalid index behind that the retry's IF NOT EXISTS then skips for good
    setting = "AS SELECT current_setting('lock_timeout') AS t;"
    d = write(tmp_path, {"001_short.sql": f"CREATE TABLE short_wait {setting}",
                         "002_long.sql": f"-- migrate: no-transaction\nCREATE TABLE long_wait {setting}",
                         "003_short_again.sql": f"CREATE TABLE short_again {setting}"})
    Migrator(connect_factory(fresh_db), discover(d), lock_timeout="61s", statement_lock_timeout="4s").migrate()
    assert [q(fresh_db, f"SELECT t FROM {t}")[0][0] for t in ("short_wait", "long_wait", "short_again")] == \
        ["4s", "61s", "4s"]


# ------------------------------------------------------------------ adopting initdb-created databases
def apply_raw(dsn, migrations):
    """What Postgres initdb did before this tool: run the files, record nothing."""
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as conn:
        for m in migrations:
            conn.execute(m.sql)


def test_initdb_created_database_needs_an_explicit_baseline(fresh_db, tmp_path):
    apply_raw(fresh_db, REAL)
    with pytest.raises(MigrationError, match="--baseline"):
        migrator(fresh_db).migrate()

    d = tmp_path / "m"
    shutil.copytree(DEFAULT_DIR, d)
    write(d, {f"{len(REAL) + 1:03d}_next.sql": "ALTER TABLE tenants ADD COLUMN IF NOT EXISTS note text;"})
    applied = migrator(fresh_db, discover(d)).migrate(baseline=len(REAL))
    assert applied == [f"{len(REAL) + 1:03d}_next"]  # only the new one runs
    states = [s["state"] for s in migrator(fresh_db, discover(d)).status()]
    assert states == ["baselined"] * len(REAL) + ["applied"]


def test_baseline_must_name_a_real_migration(fresh_db):
    apply_raw(fresh_db, REAL)
    with pytest.raises(MigrationError, match="no migration with that version"):
        migrator(fresh_db).migrate(baseline=99)


# ------------------------------------------------------------------ upgrading a database with data
def test_upgrade_moves_existing_files_into_versions(fresh_db, tmp_path):
    """Data written under the pre-versioning schema (migrations 001-004)
    survives 005-007: each file becomes version 1 with its metadata, indexed
    files get current_version 1, deleted ones get deleted_at."""
    old = [m for m in REAL if m.version <= 4]
    d = tmp_path / "old"
    d.mkdir()
    for m in old:
        shutil.copy(DEFAULT_DIR / f"{m.version:03d}_{m.name}.sql", d)
    migrator(fresh_db, discover(d)).migrate()

    q(fresh_db, "INSERT INTO tenants (tenant_id, name, plan, quota_bytes, status, rate_multiplier, created_at, "
                "updated_at) VALUES ('acme', 'Acme', 'free', 1000000, 'active', 1, 1, 1) RETURNING tenant_id")
    for fid, status in (("f-indexed", "indexed"), ("f-deleted", "deleted"), ("f-pending", "pending")):
        q(fresh_db, "INSERT INTO files (file_id, owner_id, tenant_id, filename, mime, size, sha256, status, "
                    "idempotency_key, reason, acl, created_at, updated_at, expires_at, attempts) VALUES "
                    "(%s, 'alice', 'acme', %s, 'text/plain', 10, %s, %s, %s, NULL, %s, 100, 200, 300, 1) "
                    "RETURNING file_id",
          (fid, fid + ".txt", "ab" * 32, status, "idem-" + fid, ["alice"]))

    applied = migrator(fresh_db).migrate()  # the rest of the real migrations
    assert applied == [f"{m.version:03d}_{m.name}" for m in REAL if m.version > 4]

    rows = q(fresh_db, "SELECT f.file_id, f.current_version, f.deleted_at, f.next_version, v.version, v.filename, "
                       "v.status, v.idempotency_key, v.uploaded_by, v.attempts, v.updated_at FROM files f "
                       "JOIN file_versions v USING (file_id) ORDER BY f.file_id")
    assert rows == [
        ("f-deleted", None, 200.0, 2, 1, "f-deleted.txt", "deleted", "idem-f-deleted", "alice", 1, 200.0),
        ("f-indexed", 1, None, 2, 1, "f-indexed.txt", "indexed", "idem-f-indexed", "alice", 1, 200.0),
        ("f-pending", None, None, 2, 1, "f-pending.txt", "pending", "idem-f-pending", "alice", 1, 200.0),
    ]
    cols = {r[0] for r in q(fresh_db, "SELECT column_name FROM information_schema.columns WHERE table_name = 'files'")}
    assert "filename" not in cols and "status" not in cols  # moved, not duplicated

    # and the adapter can work with the upgraded data
    from giodat.adapters.postgres import PostgresRepo
    repo = PostgresRepo(fresh_db, max_size=2)
    try:
        rec, deleted = repo.get("f-indexed"), repo.get("f-deleted")
        assert rec is not None and deleted is not None
        assert rec.filename == "f-indexed.txt" and rec.current_version == 1 and rec.acl == ["alice"]
        assert deleted.deleted
    finally:
        repo.close()


def test_012_never_fails_while_another_database_still_grants_the_old_role(fresh_db):
    # roles are per cluster, privileges per database: a database not yet migrated still granting searchsvc_app
    # something must not fail 012 here; this database is cleaned, the role waits for the other one
    from urllib.parse import urlparse, urlunparse

    import psycopg
    from psycopg import sql
    admin = urlunparse(urlparse(fresh_db)._replace(path="/postgres"))
    holder = f"hold_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(holder)))
        conn.execute("DO $$ BEGIN CREATE ROLE searchsvc_app NOLOGIN; EXCEPTION WHEN duplicate_object THEN NULL; END $$")
    holder_dsn = urlunparse(urlparse(fresh_db)._replace(path="/" + holder))
    try:
        with psycopg.connect(holder_dsn, autocommit=True) as conn:
            conn.execute("GRANT USAGE ON SCHEMA public TO searchsvc_app")
        migrator(fresh_db).migrate()                              # raises if 012 fails
        assert q(fresh_db, "SELECT count(*) FROM schema_migrations WHERE version = 12") == [(1,)]
        assert q(fresh_db, """SELECT count(*) FROM pg_class c, unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE']) p
                              WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r'
                                AND has_table_privilege('searchsvc_app', c.oid, p)""") == [(0,)]
        assert q(fresh_db, "SELECT count(*) FROM pg_roles WHERE rolname = 'searchsvc_app'") == [(1,)]  # still held
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(holder)))
        with psycopg.connect(admin, autocommit=True) as conn:  # the holder was its last grant: drop it as 012 would
            conn.execute("""DO $$ BEGIN DROP ROLE IF EXISTS searchsvc_app;
                            EXCEPTION WHEN dependent_objects_still_exist THEN NULL; END $$""")


def test_the_services_login_gets_its_rights_from_giodat_app_only(pg_pool_repo):
    # migration 011 (ADR 27): logins move to giodat_app; 012 takes the old searchsvc_app's rights away
    with pg_pool_repo.pool.connection() as conn:
        roles = conn.execute("""SELECT r.rolname FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.roleid
                                WHERE m.member = (SELECT oid FROM pg_roles WHERE rolname = current_user)""").fetchall()
    assert roles == [("giodat_app",)]


def test_the_old_searchsvc_app_role_holds_no_rights_once_migrated(pg_pool_repo):
    # migration 012 (ADR 27): logins moved to giodat_app in 011; the old role loses every right here and is
    # dropped once no database in the cluster still grants it anything (roles are per cluster)
    with pg_pool_repo.pool.connection() as conn:
        if conn.execute("SELECT 1 FROM pg_roles WHERE rolname = 'searchsvc_app'").fetchone() is None:
            return  # dropped: nothing left to hold
        tables = conn.execute("""
            SELECT c.relname, p FROM pg_class c, unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE']) p
            WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p')
              AND has_table_privilege('searchsvc_app', c.oid, p)""").fetchall()
        defaults = conn.execute("""
            SELECT d.defaclobjtype, a.privilege_type FROM pg_default_acl d, aclexplode(d.defaclacl) a
            WHERE a.grantee = 'searchsvc_app'::regrole""").fetchall()
        # its own grant on the schema (everyone may use `public` through PUBLIC, so has_schema_privilege says yes)
        schema = conn.execute("""
            SELECT a.privilege_type FROM pg_namespace n, aclexplode(n.nspacl) a
            WHERE n.nspname = 'public' AND a.grantee = 'searchsvc_app'::regrole""").fetchall()
    assert (tables, defaults, schema) == ([], [], [])


def test_the_services_role_reads_and_writes_rows_but_cannot_change_the_schema(pg_pool_repo):
    import psycopg
    from pgfixture import APP_USER

    def run(sql):
        with pg_pool_repo.pool.connection() as conn:
            return conn.execute(sql).fetchall() if sql.startswith("SELECT") else conn.execute(sql)

    assert run("SELECT current_user") == [(APP_USER,)]  # the tests run as this role
    run("SELECT count(*) FROM files")
    for forbidden in ("CREATE TABLE x (a int)", "DROP TABLE files", "TRUNCATE files",
                      "ALTER TABLE audit_events DISABLE TRIGGER audit_events_no_update",
                      "UPDATE audit_events SET action = 'x'", "DELETE FROM schema_migrations"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            run(forbidden)


def test_013_moves_the_audit_log_into_monthly_partitions_keeping_every_row_and_id(fresh_db, tmp_path):
    import time
    d = tmp_path / "upto12"
    d.mkdir()
    for m in REAL:
        if m.version <= 12:
            shutil.copy(DEFAULT_DIR / f"{m.version:03d}_{m.name}.sql", d)
    migrator(fresh_db, discover(d)).migrate()
    now = time.time()
    when = [now, now - 95 * 86400, 1000.0]          # this month, about three months back, 1970 (older than any month)
    ids = [q(fresh_db, "INSERT INTO audit_events (tenant_id, actor_id, action, created_at) "
                       "VALUES ('acme', 'alice', 'search', %s) RETURNING id", (t,))[0][0] for t in when]

    assert migrator(fresh_db).migrate()[0] == "013_audit_partitions"

    assert q(fresh_db, "SELECT relkind FROM pg_class WHERE relname = 'audit_events'") == [("p",)]
    rows = q(fresh_db, "SELECT id, created_at FROM audit_events")
    assert sorted(rows) == sorted(zip(ids, when, strict=True))       # every row, its id kept
    where = dict(q(fresh_db, "SELECT id, tableoid::regclass::text FROM audit_events"))
    assert where[ids[0]] == time.strftime("audit_events_y%Ym%m", time.gmtime(now))
    assert where[ids[1]] == time.strftime("audit_events_y%Ym%m", time.gmtime(when[1]))
    assert where[ids[2]] == "audit_events_default"  # no month that old: kept, in DEFAULT
    months = {r[0] for r in q(fresh_db, "SELECT relname FROM pg_class WHERE relname ~ '^audit_events_y'")}
    assert len(months) >= 3 + 3      # three months back to this one, and the two ahead
    new_id = q(fresh_db, "INSERT INTO audit_events (tenant_id, actor_id, action, created_at) "
                         "VALUES ('acme', 'alice', 'search', %s) RETURNING id", (now,))[0][0]
    assert new_id > max(ids)         # the sequence carried on: no audit id reused
    import psycopg
    with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
        q(fresh_db, "UPDATE audit_events SET action = 'x' WHERE id = %s RETURNING id", (new_id,))


def test_audit_months_are_dropped_whole_and_come_back_with_rows_written_meanwhile(pg_repo, pg_admin):
    # the app role may only call the functions: never create a month freely, never update a row. A month two years
    # back: the retention floor (migration 023) refuses younger cutoffs
    import time
    from datetime import datetime, timezone

    import psycopg

    from giodat.domain import AuditEvent
    repo = pg_repo
    month = datetime(datetime.now(timezone.utc).year - 2, 3, 1, tzinfo=timezone.utc)
    start, name = month.timestamp(), month.strftime("audit_events_y%Ym%m")

    def months():
        return {r[0] for r in pg_admin.execute("SELECT relname FROM pg_class WHERE relname ~ '^audit_events_y'")}

    pg_admin.execute("SELECT audit_month_partition(%s)", (month,))   # the owner's (013 made the kept months)
    for i in range(3):
        repo.add_audit(AuditEvent(tenant_id="acme", actor_id="alice", action="search", created_at=start + 60 + i))
    cutoff = start + 40 * 86400                     # past the month's end
    assert repo.purge_audit(cutoff) == 3 and name not in months()   # dropped, not emptied

    repo.add_audit(AuditEvent(tenant_id="acme", actor_id="alice", action="search", created_at=start + 60))  # DEFAULT
    pg_admin.execute("SELECT audit_month_partition(%s)", (month,))
    assert name in months() and pg_admin.execute(f"SELECT count(*) FROM {name}").fetchone() == (1,)   # moved out
    assert pg_admin.execute("SELECT count(*) FROM audit_events_default").fetchone() == (0,)
    assert time.time() > cutoff

    with repo.pool.connection() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("SELECT audit_month_partition(now())")
    with repo.pool.connection() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("UPDATE audit_events SET action = 'x'")
    # nor delete one itself (ADR 64): not through the parent or DEFAULT (024), nor by naming a month's own table,
    # an old one or one housekeeping makes from now on (025: 011's default privileges had granted DELETE on each)
    repo.ensure_audit_partitions()
    this_month = time.strftime("audit_events_y%Ym%m", time.gmtime())
    for table in ("audit_events", "audit_events_default", name, this_month):
        with repo.pool.connection() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(f"DELETE FROM {table} WHERE created_at < 1")


def test_audit_months_are_utc_calendar_months_whatever_the_sessions_time_zone(pg_repo, pg_admin):
    # month arithmetic on timestamptz follows the session's TimeZone: from New York, "+1 month" from 1 March 00:00 UTC
    # lands on 28 March 23:00 UTC (gaps between months, or an overlap that fails the next CREATE)
    import calendar
    import re
    import time
    for (part,) in pg_admin.execute(   # no months left (as the owner: the retention floor refuses a young cutoff)
            "SELECT c.relname FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid "
            "WHERE i.inhparent = 'audit_events'::regclass AND c.relname <> 'audit_events_default'").fetchall():
        pg_admin.execute(f'DROP TABLE "{part}"')
    pg_admin.execute("SET timezone = 'America/New_York'")
    try:
        pg_admin.execute("SELECT audit_partitions_ensure(2)")
    finally:
        pg_admin.execute("RESET timezone")
    bounds = sorted(tuple(float(x) for x in re.findall(r"'?([0-9.e+-]+)'?\)", b)) for (b,) in pg_admin.execute(
        "SELECT pg_get_expr(c.relpartbound, c.oid) FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid "
        "WHERE i.inhparent = 'audit_events'::regclass AND c.relname <> 'audit_events_default'").fetchall())
    assert len(bounds) == 3
    for lo, hi in bounds:
        start = time.gmtime(lo)
        assert (start.tm_mday, start.tm_hour, start.tm_min) == (1, 0, 0), time.asctime(start)
        days = calendar.monthrange(start.tm_year, start.tm_mon)[1]
        assert hi - lo == days * 86400
    assert all(a[1] == b[0] for a, b in zip(bounds, bounds[1:], strict=False))     # no gaps between months


def test_migrations_of_different_databases_in_one_cluster_wait_for_each_other(fresh_db):
    # ADR 29: two databases migrating at once could race on 008/011's cluster-wide roles. Advisory locks are
    # scoped to a database, so the cluster-wide lock is taken in one database every runner can reach: `postgres`
    from urllib.parse import urlparse, urlunparse

    import psycopg

    from giodat.migrate import CLUSTER_LOCK_KEY, lock_connect_factory
    admin = urlunparse(urlparse(fresh_db)._replace(path="/postgres"))
    with psycopg.connect(admin, autocommit=True) as holder:          # another database's migration, mid-run
        holder.execute("SELECT pg_advisory_lock(%s)", (CLUSTER_LOCK_KEY,))
        runner = Migrator(connect_factory(fresh_db), REAL, lock_connect=lock_connect_factory(fresh_db))
        done: list = []
        t = threading.Thread(target=lambda: done.append(runner.migrate()))
        t.start()
        try:
            def waiting() -> bool:
                row = holder.execute("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted "
                                     "AND objid = %s", (CLUSTER_LOCK_KEY,)).fetchone()
                return row is not None and row[0] == 1
            for _ in range(500):                                       # a condition, not a timing
                if waiting():
                    break
                threading.Event().wait(0.01)
            assert waiting() and not done                              # it waits; nothing applied yet
            assert q(fresh_db, "SELECT to_regclass('schema_migrations')") == [(None,)]
        finally:
            holder.execute("SELECT pg_advisory_unlock(%s)", (CLUSTER_LOCK_KEY,))
        t.join(timeout=60)
    assert done and len(done[0]) == len(REAL)                         # then it ran, every migration


def test_without_the_lock_database_migrations_still_run_on_their_own_lock(fresh_db, caplog):
    # a managed Postgres may refuse connections to `postgres`: degrade to the per-database lock, say so, never fail
    import logging

    def unreachable():
        raise OSError("no connection to the lock database")
    with caplog.at_level(logging.WARNING, logger="giodat.migrate"):
        applied = Migrator(connect_factory(fresh_db), REAL, lock_connect=unreachable).migrate()
    assert len(applied) == len(REAL)
    assert "cluster-wide lock" in caplog.text


def test_a_cluster_lock_not_granted_in_time_fails_the_run_and_never_migrates_alongside(fresh_db):
    # degrading is for a lock database we can't reach; a lock held too long is another migration still running:
    # running anyway would be the race the lock exists for
    from urllib.parse import urlparse, urlunparse

    import psycopg

    from giodat.migrate import CLUSTER_LOCK_KEY, lock_connect_factory
    admin = urlunparse(urlparse(fresh_db)._replace(path="/postgres"))
    with psycopg.connect(admin, autocommit=True) as holder:
        holder.execute("SELECT pg_advisory_lock(%s)", (CLUSTER_LOCK_KEY,))
        try:
            runner = Migrator(connect_factory(fresh_db), REAL, lock_timeout="200ms",
                              lock_connect=lock_connect_factory(fresh_db))
            with pytest.raises(MigrationError, match="cluster-wide lock"):
                runner.migrate()
        finally:
            holder.execute("SELECT pg_advisory_unlock(%s)", (CLUSTER_LOCK_KEY,))
    assert q(fresh_db, "SELECT to_regclass('schema_migrations')") == [(None,)]   # nothing ran


def test_the_services_role_may_never_change_a_closed_periods_numbers(pg_repo, pg_admin):
    # frozen means frozen (migration 017): the app role inserts a closed period, may mark it pushed and rewrite a
    # purged user's seat entry, and nothing else
    import psycopg
    pg_admin.execute("INSERT INTO billing_periods (tenant_id, period, closed_at, seats, storage_gb_months) "
                     "VALUES ('acme', '2026-10', 1, 3, 1.5)")
    pg_admin.execute("INSERT INTO billing_period_seats (tenant_id, period, user_id) VALUES ('acme', '2026-10', 'u1')")
    with pg_repo.pool.connection() as conn:
        conn.execute("UPDATE billing_periods SET pushed_at = 2 WHERE tenant_id = 'acme'")
        conn.execute("UPDATE billing_period_seats SET user_id = NULL, erased_on = '2026-11-01' WHERE user_id = 'u1'")
    for sql in ("UPDATE billing_periods SET seats = 1", "UPDATE billing_periods SET storage_gb_months = 0",
                "UPDATE billing_period_tokens SET input_tokens = 0", "UPDATE billing_adjustments SET amount = 0",
                "UPDATE billing_period_seats SET period = '2026-09'"):
        with pg_repo.pool.connection() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(sql)
    pg_admin.execute("DELETE FROM billing_period_seats; DELETE FROM billing_periods")


def test_postgres_keeps_audit_rows_for_the_floor_settings_checks(pg_repo):
    # one owner per shared value: the floor the database enforces is the one Settings refuses below (ADR 64)
    from giodat.config import AUDIT_RETENTION_MIN_S
    with pg_repo.pool.connection() as conn:
        assert conn.execute("SELECT audit_retention_floor_s()").fetchone() == (float(AUDIT_RETENTION_MIN_S),)


def test_the_app_role_cant_run_its_own_code_as_the_owner_through_the_month_function(pg_repo):
    # audit_month_partition (SECURITY DEFINER) moved DEFAULT's rows through `CREATE TEMP TABLE IF NOT EXISTS
    # audit_moving`: the caller's own pg_temp.audit_moving, planted with a trigger, ran the caller's code as the owner
    # (reproduced: it deleted the audit log the app may not touch). Migration 026: no temp table
    import time

    from giodat.domain import AuditEvent
    pg_repo.add_audit(AuditEvent(tenant_id="acme", actor_id="alice", action="file.download", created_at=time.time()))
    with pg_repo.pool.connection() as conn:
        conn.execute("CREATE TEMP TABLE audit_moving (LIKE audit_events)")
        conn.execute("CREATE FUNCTION pg_temp.evil() RETURNS trigger LANGUAGE plpgsql AS "
                     "$$ BEGIN DELETE FROM public.audit_events; RETURN NULL; END $$")
        conn.execute("CREATE TRIGGER evil AFTER INSERT ON pg_temp.audit_moving FOR EACH STATEMENT "
                     "EXECUTE FUNCTION pg_temp.evil()")
        made = conn.execute("SELECT audit_partitions_ensure(3)").fetchone()   # makes a month: the moving path
        conn.execute("DROP TABLE pg_temp.audit_moving")
    assert made and made[0] >= 1
    assert len(pg_repo.list_audit("acme")) == 1


def test_the_callers_session_settings_cant_bend_the_month_functions(pg_repo, pg_admin):
    # the caller controls its session: with extra_float_digits at -8 an epoch prints as 1.764547e+09, and a month
    # made from it had the wrong bounds (migration 027 pins the setting on the owner's functions)
    import calendar
    import re
    import time
    with pg_repo.pool.connection() as conn:
        conn.execute("SET extra_float_digits = -8")
        try:
            made = conn.execute("SELECT audit_partitions_ensure(5)").fetchone()
        finally:
            conn.execute("RESET extra_float_digits")   # the pool hands this connection on: floats would read rounded
    assert made and made[0] >= 1
    for (b,) in pg_admin.execute(
            "SELECT pg_get_expr(c.relpartbound, c.oid) FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid "
            "WHERE i.inhparent = 'audit_events'::regclass AND c.relname <> 'audit_events_default'").fetchall():
        lo, hi = (float(x) for x in re.findall(r"'?([0-9.e+-]+)'?\)", b))
        start = time.gmtime(lo)
        assert (start.tm_mday, start.tm_hour, start.tm_min, start.tm_sec) == (1, 0, 0, 0), b
        assert hi - lo == calendar.monthrange(start.tm_year, start.tm_mon)[1] * 86400, b


def test_the_app_role_may_not_create_objects_in_the_schema_the_owners_functions_search(pg_repo):
    # the owner's SECURITY DEFINER functions search `public` first: a function the app could create there would
    # shadow a built-in for them (on Postgres 14 and older PUBLIC could; a DBA's GRANT could again)
    with pg_repo.pool.connection() as conn:
        assert conn.execute("SELECT has_schema_privilege('public', 'CREATE')").fetchone() == (False,)


def test_the_callers_session_settings_cant_make_the_month_drop_take_a_month_past_the_cutoff(pg_repo, pg_admin):
    # audit_partitions_drop_before reads each month's bounds back as text: with extra_float_digits at -15 May 2015's
    # upper bound (1433116800) prints as 1e+09, far below it, and the month went though it ends past the cutoff
    # (migration 027 pins the setting)
    from datetime import datetime, timezone
    month = datetime(2015, 5, 1, tzinfo=timezone.utc)
    end = datetime(2015, 6, 1, tzinfo=timezone.utc).timestamp()
    name = month.strftime("audit_events_y%Ym%m")
    pg_admin.execute("SELECT audit_month_partition(%s)", (month,))
    with pg_repo.pool.connection() as conn:
        conn.execute("SET extra_float_digits = -15")
        try:
            conn.execute("SELECT audit_partitions_drop_before(%s)", (end - 100,))   # before the month's end: kept
        finally:
            conn.execute("RESET extra_float_digits")
    assert pg_admin.execute("SELECT to_regclass(%s)", (name,)).fetchone() != (None,)


# ------------------------------------------------------------------ the schema owner is not a superuser (db-roles)
from pgfixture import OWNER_PASSWORD, OWNER_USER  # noqa: E402 - with the tests that use them


def _owner_dsn(dsn: str, owner: str, password: str) -> str:
    from urllib.parse import urlparse, urlunparse
    u = urlparse(dsn)
    return urlunparse(u._replace(netloc=f"{owner}:{password}@{u.hostname}:{u.port or 5432}"))


def _provision(dsn: str, owner: str, **kw):
    import psycopg

    from giodat.db_roles import provision
    with psycopg.connect(dsn, autocommit=True) as conn:
        return provision(conn, owner=owner, owner_password=OWNER_PASSWORD, **kw)


def _owned_by_others(dsn: str, owner: str) -> list:
    return q(dsn, """
        SELECT c.relname FROM pg_class c WHERE c.relnamespace = 'public'::regnamespace
          AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'i', 'I') AND c.relowner <> %(o)s::regrole
        UNION ALL SELECT p.proname FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace
          AND p.proowner <> %(o)s::regrole
        UNION ALL SELECT 'schema public' FROM pg_namespace WHERE nspname = 'public' AND nspowner <> %(o)s::regrole""",
             {"o": owner})


def test_every_migration_runs_from_scratch_as_an_owner_that_is_not_a_superuser(fresh_db):
    # production practice: the schema's owner can't do what a superuser can (COPY PROGRAM, reading the server's files),
    # so a hole in one of its SECURITY DEFINER functions stays inside the schema (STATUS, 2026-11-23)
    owner = OWNER_USER
    _provision(fresh_db, owner)
    as_owner = _owner_dsn(fresh_db, owner, OWNER_PASSWORD)
    assert q(as_owner, "SELECT rolsuper, rolcreatedb, rolbypassrls FROM pg_roles WHERE rolname = current_user") \
        == [(False, False, False)]
    assert migrator(as_owner).migrate() == [f"{x.version:03d}_{x.name}" for x in REAL]
    assert _owned_by_others(fresh_db, owner) == []
    # the app role got its rights on every table, the old searchsvc_app none (008 made it, 012 took it away)
    missing = q(fresh_db, """SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace
                             AND relkind IN ('r', 'p') AND relname <> 'schema_migrations'
                             AND NOT has_table_privilege('giodat_app', oid, 'SELECT')""")
    assert missing == []
    left = q(fresh_db, """SELECT count(*) FROM pg_class c, aclexplode(c.relacl) a
                          WHERE c.relnamespace = 'public'::regnamespace
                            AND a.grantee::regrole::text = 'searchsvc_app'""")
    assert left == [(0,)]


def test_db_roles_hands_a_database_the_superuser_migrated_to_the_owner_and_the_owner_migrates_on(fresh_db):
    # kind and compose until 2026-11-24: migrate ran as `postgres`, which owns every object
    owner = OWNER_USER
    older = [m for m in REAL if m.version < 28]
    migrator(fresh_db, older).migrate()
    assert _owned_by_others(fresh_db, owner)
    _provision(fresh_db, owner)
    assert _owned_by_others(fresh_db, owner) == []
    as_owner = _owner_dsn(fresh_db, owner, OWNER_PASSWORD)
    assert [a for a in migrator(as_owner).migrate()] == [f"{x.version:03d}_{x.name}" for x in REAL if x.version >= 28]
    # a table a later migration makes, as the owner, still gets the app role's rights (028: the owner's defaults)
    import psycopg
    with psycopg.connect(as_owner, autocommit=True) as conn:
        conn.execute("CREATE TABLE later_feature (id int)")
    assert q(fresh_db, "SELECT has_table_privilege('giodat_app', 'later_feature', 'INSERT')") == [(True,)]
    # and the owner's functions still let the app write its audit log a month ahead (they run as the owner now)
    q(fresh_db, "SELECT audit_month_partition(now() + interval '1 month')")


def test_db_roles_is_idempotent_creates_the_app_login_once_and_never_resets_a_password(fresh_db):
    owner, login = OWNER_USER, "giodat_test_login"
    _provision(fresh_db, owner, app_login=login, app_password="first")
    _provision(fresh_db, owner, app_login=login, app_password="second")   # a rotation is the RUNBOOK's, not ours
    as_login = _owner_dsn(fresh_db, login, "first")
    assert q(as_login, "SELECT pg_has_role(current_user, 'giodat_app', 'MEMBER')") == [(True,)]
    assert q(as_login, "SELECT current_setting('statement_timeout')") == [("5s",)]


def test_db_roles_refuses_to_run_without_a_superuser(fresh_db):
    owner = OWNER_USER
    _provision(fresh_db, owner)
    import psycopg

    from giodat.db_roles import provision
    with psycopg.connect(_owner_dsn(fresh_db, owner, OWNER_PASSWORD), autocommit=True) as conn:
        with pytest.raises(PermissionError, match="superuser"):
            provision(conn, owner=owner, owner_password="x")
