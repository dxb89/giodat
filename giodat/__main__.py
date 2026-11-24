"""CLI entry point.

  python -m giodat api [--host 0.0.0.0 --port 8000]
  python -m giodat worker {finalizer|scan|extract|index|deleter|acl}
  python -m giodat relay
  python -m giodat extractor --socket PATH|tcp://HOST:PORT   (the no-network extraction sandbox)
  python -m giodat reindex --into chunks-v2 [--swap] [--shards N] [--route-by-tenant]
  python -m giodat reconciler [--interval 60]
  python -m giodat housekeeping [--interval 3600]
  python -m giodat db-roles [--owner giodat_owner] [--app-login giodat]   (as a superuser, before migrate)
  python -m giodat token --user alice --tenant acme [--email a@acme.com --name Alice]
  python -m giodat admin tenant-suspend|tenant-activate <tenant_id>
  python -m giodat admin tenant-update <tenant_id> [--quota-gb N] [--plan P] [--rate-multiplier X]
                                                     [--name N] [--keep-versions N]
  python -m giodat admin user-deactivate|user-activate|user-purge <user_id>
  python -m giodat admin dlq-replay [--dry-run]          (docs/RUNBOOK.md "Replaying the dead letter queue")
  python -m giodat admin sweep-orphans [--delete]        (docs/RUNBOOK.md "Orphaned storage objects")
  python -m giodat admin move-artifacts [--dry-run]      (once, ADR 70/71: docs/RUNBOOK.md "Moving the old artifacts")
"""
from __future__ import annotations

import argparse
import signal
import threading
from typing import Optional, Sequence

from .bootstrap import Container
from .config import Settings, Topics
from .worker import PeriodicRunner


def run_admin(container: Container, args: argparse.Namespace) -> dict:
    from .domain import AccountStatus, TenantStatus
    # the runbook's tools (docs/RUNBOOK.md): no target
    if args.action == "dlq-replay":
        return container.dlq_replay().run(apply=not args.dry_run)
    if args.action == "move-artifacts":   # ADR 70 step 2 (ADR 71): once, with the artifacts-move identity
        from . import artifacts
        return artifacts.move_old(container.store, container.settings, apply=not args.dry_run)
    if args.action == "sweep-orphans":
        report = container.orphan_sweep.run(delete=args.delete)
        return {**report, "orphans": report["orphans"][:1000], "orphans_total": len(report["orphans"])}
    if not args.target:
        raise SystemExit(f"admin {args.action} needs a target")
    a, t = container.admin, args.target
    if args.action == "tenant-suspend":
        return a.set_tenant_status(t, TenantStatus.SUSPENDED)
    if args.action == "tenant-activate":
        return a.set_tenant_status(t, TenantStatus.ACTIVE)
    if args.action == "tenant-update":
        quota = int(args.quota_gb * 1024 ** 3) if args.quota_gb is not None else None
        return a.update_tenant(t, quota_bytes=quota, plan=args.plan, rate_multiplier=args.rate_multiplier,
                               name=args.name, keep_versions=args.keep_versions)
    if args.action == "user-deactivate":
        return a.set_user_status(t, AccountStatus.DEACTIVATED)
    if args.action == "user-activate":
        return a.set_user_status(t, AccountStatus.ACTIVE)
    return a.purge_user(t)


def mint_dev_token(settings: Settings, user: str, tenant: str, ttl: int = 3600,
                   email: Optional[str] = None, name: Optional[str] = None) -> str:
    import time

    import jwt
    if not settings.jwt_secret:
        raise SystemExit("JWT_SECRET is not set (dev tokens are HS256 only)")
    now = int(time.time())
    claims = {"sub": user, settings.jwt_tenant_claim: tenant, "iat": now, "exp": now + ttl}
    if email:
        claims["email"], claims["email_verified"] = email, True  # dev: whatever was typed
    if name:
        claims["name"] = name
    if settings.jwt_issuer:
        claims["iss"] = settings.jwt_issuer
    if settings.jwt_audience:
        claims["aud"] = settings.jwt_audience
    return jwt.encode(claims, settings.jwt_secret, algorithm="HS256")


def main(argv: Optional[Sequence[str]] = None) -> None:
    parser = argparse.ArgumentParser(prog="giodat")
    sub = parser.add_subparsers(dest="cmd", required=True)
    api = sub.add_parser("api")
    api.add_argument("--host", default="0.0.0.0")
    api.add_argument("--port", type=int, default=8000)
    w = sub.add_parser("worker")
    w.add_argument("stage", choices=list(Topics().consumers))   # in the pipeline's order
    mg = sub.add_parser("migrate", help="apply pending database migrations (migrations/NNN_*.sql)")
    mg.add_argument("--status", action="store_true", help="list migrations and their state, change nothing")
    mg.add_argument("--check", action="store_true", help="exit 1 if any migration is pending (deploy gate)")
    mg.add_argument("--baseline", type=int, metavar="N",
                    help="adopt a database created by initdb: record 001..N as applied, then migrate")
    mg.add_argument("--dir", default=None, help="migrations directory (default: ./migrations)")
    dr = sub.add_parser("db-roles", help="as a superuser, before migrate: the schema owner (no superuser), giodat_app, "
                                         "the services' login; hands what a superuser made in `public` to the owner")
    dr.add_argument("--owner", default="giodat_owner", help="the schema owner migrate logs in as")
    dr.add_argument("--app-login", default="giodat", help="the services' login (a member of giodat_app)")
    ex = sub.add_parser("extractor", help="serve the extraction sandbox (compose: a Unix socket, no network)")
    ex.add_argument("--socket", required=True,
                    help="a Unix socket path, or tcp://HOST:PORT on Kubernetes (its own pod, no egress: ADR 28)")
    ex.add_argument("--concurrency", type=int, default=1,
                    help="sandboxes at once (memory: N x EXTRACT_MEM_BYTES); extract workers sharing it")
    ri = sub.add_parser("reindex", help="rebuild the search index from Postgres + artifacts into a new index")
    ri.add_argument("--into", required=True, help="the new index (e.g. chunks-v2); created, or continued after a crash")
    ri.add_argument("--swap", action="store_true", help="then point the search alias at it (after checking the count)")
    ri.add_argument("--shards", type=int, help="number_of_shards (default: es/chunks-index.json's)")
    ri.add_argument("--route-by-tenant", action=argparse.BooleanOptionalAction, default=None,
                    help="route by tenant + require routing (default: ES_ROUTE_BY_TENANT)")
    ri.add_argument("--mapping", default=None, help="index template (default: es/chunks-index.json)")
    sub.add_parser("relay")
    sub.add_parser("retrier", help="send messages in the retry tier topics back to their stage when due")
    rc = sub.add_parser("reconciler")
    rc.add_argument("--interval", type=float, default=60.0)
    hk = sub.add_parser("housekeeping")
    hk.add_argument("--interval", type=float, default=3600.0)
    tk = sub.add_parser("token", help="mint a dev JWT signed with JWT_SECRET (HS256)")
    tk.add_argument("--user", required=True)
    tk.add_argument("--tenant", required=True)
    tk.add_argument("--ttl", type=int, default=3600)
    tk.add_argument("--email")
    tk.add_argument("--name")
    ad = sub.add_parser("admin", help="operator actions")
    ad.add_argument("action", choices=["tenant-suspend", "tenant-activate", "tenant-update",
                                       "user-deactivate", "user-activate", "user-purge",
                                       "dlq-replay", "sweep-orphans", "move-artifacts"])
    ad.add_argument("target", nargs="?", help="the tenant or user (not for dlq-replay, sweep-orphans, move-artifacts)")
    ad.add_argument("--dry-run", action="store_true",
                    help="dlq-replay / move-artifacts: count what would be done, change nothing")
    ad.add_argument("--delete", action="store_true",
                    help="sweep-orphans: delete the orphans (without it: only list them)")
    ad.add_argument("--quota-gb", type=float)
    ad.add_argument("--plan")
    ad.add_argument("--rate-multiplier", type=float)
    ad.add_argument("--name")
    ad.add_argument("--keep-versions", type=int)
    args = parser.parse_args(argv)

    if args.cmd == "extractor":  # before Container: this process has no network and no credentials
        from .adapters.extractors import extractor_server
        s = Settings.from_env()
        server = extractor_server(args.socket, s.extract_timeout_s, s.extract_mem_bytes, args.concurrency)
        signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown).start())
        print(f"extractor listening on {args.socket}", flush=True)
        server.serve_forever()
        return

    if args.cmd == "reindex":
        import json
        import logging
        from pathlib import Path

        from .reindex import Reindexer, ReindexError, index_body, rebuild
        logging.basicConfig(level=logging.INFO)
        container = Container(Settings.from_env())
        s = container.settings
        routed = s.es_route_by_tenant if args.route_by_tenant is None else args.route_by_tenant
        default = Path(__file__).resolve().parent.parent / "es/chunks-index.json"
        template = Path(args.mapping) if args.mapping else default
        body = index_body(json.loads(template.read_text()), container.embedder.model, s.embedding_dims,
                          args.shards, routed)
        target = container.elastic_index(args.into, routed)
        reindexer = Reindexer(s, container.repo, container.store, container.embedder, target)
        try:
            report = rebuild(container.index, reindexer, args.into, body, args.swap,
                             progress=lambda r: print(f"... {r.files} files, {r.chunks} chunks", flush=True))
        except ReindexError as exc:
            raise SystemExit(f"reindex: {exc}") from None
        print(json.dumps(report, indent=2))
        if args.swap and routed != s.es_route_by_tenant:
            print(f"now set ES_ROUTE_BY_TENANT={'true' if routed else 'false'} on every app container")
        return

    if args.cmd == "admin":
        import json
        print(json.dumps(run_admin(Container(Settings.from_env()), args), indent=2))
        return

    if args.cmd == "migrate":
        import logging
        from pathlib import Path

        from .migrate import DEFAULT_DIR, MigrationError, Migrator, connect_factory, discover, lock_connect_factory
        logging.basicConfig(level=logging.INFO, format="%(message)s")
        settings = Settings.from_env()
        directory = Path(args.dir or settings.migrations_dir or DEFAULT_DIR)
        migrator = Migrator(connect_factory(settings.database_url), discover(directory),
                            lock_connect=lock_connect_factory(settings.database_url))
        try:
            if args.status or args.check:
                rows = migrator.status()
                for r in rows:
                    print(f"{r['version']:03d}  {r['state']:<9}  {r['name']}")
                bad = [r for r in rows if r["state"] in ("pending", "changed")]
                raise SystemExit(1 if args.check and bad else 0)
            applied = migrator.migrate(baseline=args.baseline)
            print("applied: " + ", ".join(applied) if applied else "database is up to date")
        except MigrationError as exc:
            raise SystemExit(f"migrate: {exc}") from None
        return

    if args.cmd == "db-roles":
        import psycopg

        from .db_roles import provision
        settings = Settings.from_env()   # DATABASE_URL: a superuser's; DB_OWNER_PASSWORD, DB_APP_PASSWORD
        if not (settings.db_owner_password and settings.db_app_password):
            raise SystemExit("db-roles: set DB_OWNER_PASSWORD and DB_APP_PASSWORD")
        try:
            with psycopg.connect(settings.database_url, autocommit=True) as conn:
                moved = provision(conn, owner=args.owner, owner_password=settings.db_owner_password,
                                  app_login=args.app_login, app_password=settings.db_app_password,
                                  statement_timeout_ms=settings.db_statement_timeout_ms)
        except (PermissionError, psycopg.OperationalError) as exc:
            raise SystemExit(f"db-roles: {exc}") from None
        print(f"db-roles: {args.owner} owns the schema ({moved} objects moved to it); "
              f"{args.app_login} is in giodat_app")
        return

    if args.cmd == "token":
        print(mint_dev_token(Settings.from_env(), args.user, args.tenant, args.ttl, args.email, args.name))
        return

    from . import metrics
    from .obs import setup_logging
    settings = Settings.from_env()
    setup_logging(settings.log_level, json_logs=settings.log_format == "json")
    container = Container(settings)
    if container.settings.otel_exporter_otlp_endpoint:   # not the extractor: it returned above (no network)
        from .adapters import tracing
        service = {"api": "api-internal" if container.settings.platform_api_enabled else "api",
                   "worker": f"worker-{getattr(args, 'stage', '')}"}.get(args.cmd, args.cmd)
        tracing.install(f"giodat-{service}", container.settings.otel_exporter_otlp_endpoint)
    if args.cmd != "api" or not container.settings.metrics_on_api_port:
        # internal port (not exposed publicly); the API's public port has no /metrics
        metrics.serve(container.settings.metrics_port)

    if args.cmd == "api":
        import uvicorn

        from .api import create_app
        uvicorn.run(create_app(container), host=args.host, port=args.port)
        return

    consumer = None
    if args.cmd == "worker":
        if args.stage == "index" and (problem := container.embedding_check.mismatch()):
            raise SystemExit(f"worker index: {problem}")  # fail at deploy, not at the first message
        runner = container.stage_runner(args.stage)
        consumer = runner.consumer
    elif args.cmd == "retrier":
        if not container.settings.retry_tiers:
            raise SystemExit("RETRY_TIERS is empty: nothing to do")
        runner = container.retrier()
        consumer = runner.consumer
    elif args.cmd == "relay":
        runner = PeriodicRunner("relay", container.relay.run_once, interval_s=0.5, traced=False)
    elif args.cmd == "reconciler":
        runner = PeriodicRunner("reconciler", container.reconciler.run_once, interval_s=args.interval)
    else:
        runner = PeriodicRunner("housekeeping", container.housekeeper.run_once, interval_s=args.interval)

    signal.signal(signal.SIGTERM, runner.stop)
    signal.signal(signal.SIGINT, runner.stop)
    try:
        runner.run()
    finally:
        if consumer is not None:
            consumer.close()


if __name__ == "__main__":
    main()
