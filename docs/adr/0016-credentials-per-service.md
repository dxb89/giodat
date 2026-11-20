# 16. Credentials per service

- Date: 2026-11-03
- Status: Accepted; the role renamed by 27, the old one dropped by 29

- Every container got the same environment: the Postgres superuser, an Admin storage key, the
  JWT secret and the LLM key. One exploited parser in the extract worker would have meant
  forged tokens for any user and every tenant's data.
- Postgres: one `searchsvc_app` role for all services (migration 008), not one per service: they
  all need row access to the same tables, and the line worth drawing is DML vs DDL/owner. The
  role is created in the migration (NOLOGIN, so no password in the repo); logins are the
  deployment's job (`init-db-roles` in compose). The shared test suite connects as that role
  (`pgfixture.pg_app_dsn`), so a missing grant fails tests, not production.
- Storage: a key per service, scoped by bucket (SeaweedFS `Action:bucket`; prefixes aren't used,
  the extract worker can still overwrite clean objects, not just artifacts).
- `test_deploy_config.py` keeps compose honest: only `api`/`api-internal` hold `JWT_SECRET` and
  `ANTHROPIC_API_KEY`, no app service uses the Admin key.
