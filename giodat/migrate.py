"""Versioned schema migrations for Postgres.

`migrations/NNN_name.sql` files are applied in order, each in its own
transaction, and recorded in `schema_migrations` with a checksum:

- an advisory lock serialises concurrent runs (several containers starting at once), and a second one, taken in
  the cluster's `postgres` database, serialises the migrations of different databases of one cluster (they share
  roles: ADR 29, 52);
- a migration that was edited after being applied is an error (write a new one);
- `-- migrate: no-transaction` on the first line runs a file outside a
  transaction (e.g. `CREATE INDEX CONCURRENTLY`); such a file holds exactly one statement. A concurrent build
  deadlocks with a second run waiting for the advisory lock (it waits for that run's statement): run it from a
  single `migrate` until the wait is a `pg_try_advisory_lock` loop (docs/STATUS.md);
- databases created before this tool existed (schema applied by Postgres
  initdb) are adopted with `--baseline N`: versions <= N are recorded as
  already applied, later ones run.

Run: `python -m giodat migrate` (`--status`, `--check`, `--baseline N`).
Deploy order: migrate first, then roll out code. Migrations must stay
backward compatible with the previous release (expand, then contract later).
"""
from __future__ import annotations

import hashlib
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Callable, LiteralString, Optional, cast

if TYPE_CHECKING:  # for annotations only
    from psycopg import Connection

log = logging.getLogger(__name__)

DEFAULT_DIR = Path(__file__).resolve().parent.parent / "migrations"
LOCK_KEY = 0x5EA2C5  # advisory lock key: never change it (old and new runners must take the same lock)
# Advisory locks are scoped to a database, so the cluster-wide one is taken in a database every runner reaches (the
# maintenance database, `postgres`), under its own key: never LOCK_KEY (a database named `postgres` takes both)
CLUSTER_LOCK_KEY = 0x5EA2C6
LOCK_DATABASE = "postgres"
_NAME = re.compile(r"^(\d{3,})_([a-z0-9_]+)\.sql$")
NO_TRANSACTION = "-- migrate: no-transaction"


class MigrationError(Exception):
    pass


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str
    checksum: str
    transactional: bool


def checksum(sql: str) -> str:
    return hashlib.sha256(sql.replace("\r\n", "\n").encode()).hexdigest()


def discover(directory: Path = DEFAULT_DIR) -> list[Migration]:
    found: dict[int, Migration] = {}
    for path in sorted(Path(directory).glob("*.sql")):
        m = _NAME.fullmatch(path.name)
        if not m:
            raise MigrationError(f"{path.name}: expected NNN_name.sql (lowercase, underscores)")
        version = int(m.group(1))
        if version in found:
            raise MigrationError(f"two migrations with version {version}: {found[version].name}, {m.group(2)}")
        sql = path.read_text()
        first = sql.lstrip().splitlines()[0].strip().lower() if sql.strip() else ""
        transactional = first != NO_TRANSACTION
        # psycopg sends a multi-statement string as one implicit transaction, which
        # CREATE INDEX CONCURRENTLY & co. refuse. shortcut: a ';' inside a string literal
        # counts as a separator too; fine for the DDL these files hold.
        code = re.sub(r"--[^\n]*", "", sql)
        if not transactional and len([s for s in code.split(";") if s.strip()]) != 1:
            raise MigrationError(f"{path.name}: a no-transaction migration must hold exactly one statement")
        found[version] = Migration(version, m.group(2), sql, checksum(sql), transactional=transactional)
    return [found[v] for v in sorted(found)]


_CREATE = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version     integer PRIMARY KEY,
    name        text NOT NULL,
    checksum    text NOT NULL,
    applied_at  timestamptz NOT NULL DEFAULT now(),
    duration_ms integer NOT NULL DEFAULT 0,
    baselined   boolean NOT NULL DEFAULT false
)"""


def _file_sql(m: Migration) -> LiteralString:
    """A migration file's SQL: from the repository, never from input (psycopg wants that stated)."""
    return cast(LiteralString, m.sql)


class Migrator:
    """`connect()` returns a psycopg connection with autocommit on."""

    def __init__(self, connect: Callable[[], Connection], migrations: list[Migration],
                 lock_timeout: str = "60s", clock: Callable[[], float] = time.monotonic,
                 lock_connect: Optional[Callable[[], Connection]] = None, statement_lock_timeout: str = "5s",
                 lock_attempts: int = 20, sleep: Callable[[float], None] = time.sleep):
        self.connect = connect
        self.migrations = migrations
        self.lock_timeout = lock_timeout      # waiting for another run (the advisory locks)
        # waiting for a table a migration changes: while it waits, every later query on that table queues behind it,
        # so give up after a few seconds (the queue goes on) and try again after a pause, `lock_attempts` times
        # (common practice for online migrations; the defaults: 20 x (5 s + 1 s), about 2 minutes)
        self.statement_lock_timeout = statement_lock_timeout
        self.lock_attempts = lock_attempts
        self.sleep = sleep
        self.clock = clock
        self.lock_connect = lock_connect  # the cluster-wide lock's connection (lock_connect_factory); None: none

    def _cluster_lock(self) -> Optional[Connection]:
        """Wait for the cluster-wide lock (another database's migration holds it), as long as `lock_timeout`; past it,
        the run fails (running alongside would be the race the lock prevents). Only a lock database we can't reach
        degrades (a managed Postgres may refuse connections to its maintenance database): then the per-database lock
        alone serialises runs, as before, said in the log."""
        if self.lock_connect is None:
            return None
        try:
            conn = self.lock_connect()
        except Exception as exc:  # noqa: BLE001 - can't reach the lock database: degrade to the per-database lock
            log.warning("migrate: no cluster-wide lock (%s: %s); databases of this cluster could migrate at once",
                        type(exc).__name__, exc)
            return None
        try:
            from psycopg import errors, sql
            conn.execute(sql.SQL("SET lock_timeout = {}").format(sql.Literal(self.lock_timeout)))
            conn.execute("SELECT pg_advisory_lock(%s)", (CLUSTER_LOCK_KEY,))
            return conn
        except errors.LockNotAvailable:
            conn.close()
            raise MigrationError(f"another migration on this cluster held the cluster-wide lock for over "
                                 f"{self.lock_timeout}: run again when it's done") from None
        except BaseException:
            conn.close()
            raise

    # ------------------------------------------------------------ inspection
    @staticmethod
    def _applied(conn: Connection) -> dict[int, tuple[str, str, bool]]:
        row = conn.execute("SELECT to_regclass('schema_migrations') IS NOT NULL").fetchone()
        if not (row and row[0]):
            return {}
        rows = conn.execute("SELECT version, name, checksum, baselined FROM schema_migrations").fetchall()
        return {v: (n, c, b) for v, n, c, b in rows}

    @staticmethod
    def _legacy_schema(conn: Connection) -> bool:
        """Tables from an initdb-applied schema, but no migration history."""
        row = conn.execute("SELECT to_regclass('schema_migrations') IS NULL "
                           "AND to_regclass('files') IS NOT NULL").fetchone()
        return bool(row and row[0])

    def status(self) -> list[dict]:
        conn = self.connect()
        try:
            applied = self._applied(conn)
        finally:
            conn.close()
        out = []
        for m in self.migrations:
            row = applied.get(m.version)
            state = "pending" if row is None else ("changed" if row[1] != m.checksum else
                                                   "baselined" if row[2] else "applied")
            out.append({"version": m.version, "name": m.name, "state": state})
        known = {m.version for m in self.migrations}
        out += [{"version": v, "name": n, "state": "unknown"} for v, (n, _, _) in sorted(applied.items())
                if v not in known]  # applied by a newer release
        return out

    def pending(self) -> list[Migration]:
        states = {s["version"]: s["state"] for s in self.status()}
        return [m for m in self.migrations if states.get(m.version) == "pending"]

    # ------------------------------------------------------------ migrate
    def migrate(self, baseline: Optional[int] = None) -> list[str]:
        """Apply pending migrations; returns the names applied."""
        cluster = self._cluster_lock()
        try:
            return self._migrate(baseline)
        finally:
            if cluster is not None:
                try:   # closing the session frees the lock anyway: an error here mustn't hide the run's own result
                    cluster.execute("SELECT pg_advisory_unlock(%s)", (CLUSTER_LOCK_KEY,))
                except Exception as exc:  # noqa: BLE001
                    log.warning("migrate: releasing the cluster-wide lock: %s", exc)
                finally:
                    cluster.close()

    def _migrate(self, baseline: Optional[int]) -> list[str]:
        conn = self.connect()
        done: list[str] = []
        try:
            from psycopg import sql
            # don't queue behind app locks forever
            conn.execute(sql.SQL("SET lock_timeout = {}").format(sql.Literal(self.lock_timeout)))
            conn.execute("SELECT pg_advisory_lock(%s)", (LOCK_KEY,))
            conn.execute(sql.SQL("SET lock_timeout = {}").format(sql.Literal(self.statement_lock_timeout)))
            try:
                if baseline is None and self._legacy_schema(conn):
                    raise MigrationError(
                        "this database has tables but no migration history (it was created by Postgres initdb "
                        "from migrations/). Record what it already has, then migrate: "
                        "`python -m giodat migrate --baseline N`, N = the last migration that was in "
                        "migrations/ when the database was created (or recreate it: docker compose down -v).")
                conn.execute(_CREATE)
                applied = self._applied(conn)
                self._verify(applied)
                if baseline is not None:
                    self._baseline(conn, applied, baseline)
                    applied = self._applied(conn)
                for m in self.migrations:
                    if m.version in applied:
                        continue
                    done.append(self._apply(conn, m))
            finally:
                conn.execute("SELECT pg_advisory_unlock(%s)", (LOCK_KEY,))
        finally:
            conn.close()
        return done

    def _verify(self, applied: dict) -> None:
        by_version = {m.version: m for m in self.migrations}
        for v, (_name, recorded, _) in sorted(applied.items()):
            m = by_version.get(v)
            if m is None:
                continue  # applied by a newer release: fine, nothing to do
            if m.checksum != recorded:
                raise MigrationError(f"migration {v:03d}_{m.name} was changed after it was applied; "
                                     "revert the edit and add a new migration instead")
        # no gaps: a pending migration older than an applied one means branches crossed
        newest = max(applied, default=0)
        missing = [m for m in self.migrations if m.version < newest and m.version not in applied]
        if missing:
            raise MigrationError(f"migration {missing[0].version:03d}_{missing[0].name} is older than the newest "
                                 f"applied one ({newest:03d}) but was never applied; renumber it")

    def _baseline(self, conn: Connection, applied: dict, upto: int) -> None:
        known = [m for m in self.migrations if m.version <= upto]
        if not known or known[-1].version != upto:
            raise MigrationError(f"--baseline {upto}: no migration with that version")
        for m in known:
            if m.version not in applied:
                conn.execute("INSERT INTO schema_migrations (version, name, checksum, baselined) "
                             "VALUES (%s, %s, %s, true)", (m.version, m.name, m.checksum))
        log.info("baselined migrations up to %03d", upto)

    def _apply(self, conn: Connection, m: Migration) -> str:
        """Apply `m`, retrying a lock wait that timed out (nothing of it was applied: its transaction rolled back)."""
        from psycopg import errors, sql
        label = f"{m.version:03d}_{m.name}"
        if not m.transactional:
            # its reason to exist is CREATE INDEX CONCURRENTLY, which blocks no query while it waits; cut short, it
            # would leave an invalid index that the retry's IF NOT EXISTS then skips: the long wait, no retry
            conn.execute(sql.SQL("SET lock_timeout = {}").format(sql.Literal(self.lock_timeout)))
            try:
                return self._apply_once(conn, m, label)
            finally:
                conn.execute(sql.SQL("SET lock_timeout = {}").format(sql.Literal(self.statement_lock_timeout)))
        for attempt in range(1, self.lock_attempts + 1):
            try:
                return self._apply_once(conn, m, label)
            except MigrationError as exc:
                if not isinstance(exc.__cause__, errors.LockNotAvailable):
                    raise
                if attempt == self.lock_attempts:
                    raise MigrationError(f"{label}: a table it changes stayed busy (a lock not granted within "
                                         f"{self.statement_lock_timeout}, {attempt} times): run again when the "
                                         "long query or transaction holding it is done") from exc.__cause__
                log.warning("%s: a table it changes is busy (lock not granted within %s); attempt %d of %d, "
                            "trying again", label, self.statement_lock_timeout, attempt, self.lock_attempts)
                self.sleep(1.0)
        raise AssertionError("unreachable")   # lock_attempts >= 1

    def _apply_once(self, conn: Connection, m: Migration, label: str) -> str:
        log.info("applying %s", label)
        start = self.clock()
        record = ("INSERT INTO schema_migrations (version, name, checksum, duration_ms) VALUES (%s, %s, %s, %s)")
        try:
            if m.transactional:
                with conn.transaction():
                    conn.execute(_file_sql(m))
                    conn.execute(record, (m.version, m.name, m.checksum, int((self.clock() - start) * 1000)))
            else:
                conn.execute(_file_sql(m))  # outside a transaction: make it idempotent (IF NOT EXISTS)
                conn.execute(record, (m.version, m.name, m.checksum, int((self.clock() - start) * 1000)))
        except Exception as exc:
            raise MigrationError(f"{label} failed: {exc}") from exc
        return label


def connect_factory(dsn: str) -> Callable[[], Connection]:
    def connect() -> Connection:
        import psycopg
        return psycopg.connect(dsn, autocommit=True)
    return connect


def lock_connect_factory(dsn: str, database: str = LOCK_DATABASE) -> Callable[[], Connection]:
    """The same server and login as `dsn`, in the database the cluster-wide lock lives in."""
    from urllib.parse import urlparse, urlunparse
    return connect_factory(urlunparse(urlparse(dsn)._replace(path="/" + database)))
