# 13. Test parity, migrations, locks, multipart cleanup

- Date: 2026-11-01
- Status: Accepted; its two-repository test suite replaced by ADR 65 (Postgres only)

- **One suite, two repositories**: the `c` fixture is parametrised over MemoryRepo and
  PostgresRepo, so every service test checks both, instead of a separate repository-only contract
  suite that would test less and drift. The temporary Postgres comes from TEST_DATABASE_URL (CI
  service container), local binaries, or testcontainers.
- **Own migration runner, not Alembic or Flyway**:
  - Alembic's value is SQLAlchemy models and autogenerate, and this codebase has no ORM, so it would
    only add SQLAlchemy as a dependency to run raw SQL files.
  - Flyway fits raw SQL well but adds a JVM image to the stack.
  - The runner is about 150 lines, keeps the existing file names, and does the essentials (history
    table, checksums, advisory lock, transactional files, baseline for initdb-created databases).
    It is tested against real Postgres.
  - Moving to Flyway later is mechanical: rename the files to `V{N}__name.sql` and baseline.
- **Locks generated in containers** (`make lock`) so contributors don't need uv installed. Builds
  refuse to run without locks rather than silently resolving fresh versions.
- **Multipart orphans, three layers**: abort on failure in the code path, a bucket lifecycle rule,
  and a housekeeping sweep (storage-agnostic, since SeaweedFS lifecycle support for this rule is
  uncertain). The sweep's age limit must exceed the pending TTL so resumable uploads survive.
