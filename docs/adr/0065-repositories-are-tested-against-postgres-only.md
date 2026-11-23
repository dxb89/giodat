# 65. Repositories are tested against Postgres only

- Date: 2026-11-23
- Status: Accepted; replaces invariant 9's twin rule (the memory repository mirroring Postgres)

`MemoryRepo` (~730 lines of `adapters/memory.py`) mirrored `PostgresRepo` so the service tests could run without a
database, and the shared suite ran each test on both. Keeping it identical cost more as the code grew: 15 of 20
commits touching `postgres.py` in November changed it too, and it drifted anyway. On 2026-11-23 alone the reviews
found five ways memory answered differently (update fields it should refuse, `updated_at`, enum statuses, email
case, the empty email), each fixed and pinned. A test that passes on a double which behaves unlike production
proves less than it seems.

Common practice: test repositories and the services that use them against the real database, in a container;
keep fakes for external systems whose behaviour is simple to imitate.

Decided (the user, raised 2026-11-22, chosen 2026-11-23): `PostgresRepo` is the only repository. Every repository
and service test runs on a temporary, migrated Postgres (`tests/pgfixture.py`: `TEST_DATABASE_URL`, local
binaries, or testcontainers), emptied for each test. The other memory adapters stay, as doubles of the external
systems (object storage, Kafka, Elasticsearch, ClamAV, Redis, the billing provider). A memory container refuses to
make a repository; the tests give it Postgres's (`tests/conftest.py`: `container`). Tests that read `MemoryRepo`'s
internals now assert through the ports or the owner's connection.

Consequences: every test run needs Postgres (CI already required it); the memory-only quick run (`make test-fast`,
`GIODAT_TEST_BACKENDS=memory`) is gone, and the full suite runs each test once instead of twice. A repository change
is one change, not two. CLAUDE.md's invariant 9 and its test rules say so.
