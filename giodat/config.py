"""Settings loaded from environment variables (12-factor style)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from itertools import pairwise


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


def _env_int(name: str, default: int) -> int:
    return int(os.environ.get(name, str(default)))


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    return default if raw is None else raw.strip().lower() in ("1", "true", "yes", "on")


def _env_list(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    raw = os.environ.get(name)
    return default if raw is None else tuple(p.strip() for p in raw.split(",") if p.strip())


# The audit log's minimum retention: Postgres refuses to purge younger rows (migrations/023,
# audit_retention_floor_s: the same number, checked by a test); AUDIT_RETENTION_S below it is refused at start.
AUDIT_RETENTION_MIN_S = 365 * 86400


@dataclass(frozen=True)
class Topics:
    s3_events: str = "s3-events"  # storage events + explicit finalize requests
    uploaded: str = "files.uploaded"
    scanned: str = "files.scanned"
    extracted: str = "files.extracted"
    deleted: str = "files.deleted"
    acl: str = "files.acl"
    dlq: str = "files.dlq"

    @property
    def consumers(self) -> dict[str, str]:
        """Each consumer worker and the topic it reads: the one table the CLI's choices, the wiring
        (bootstrap.stage), the retrier's targets (Settings.stage_topics) and the reconciler's re-sends
        (with domain.STAGE_INPUT) are taken from."""
        return {"finalizer": self.s3_events, "scan": self.uploaded, "extract": self.scanned,
                "index": self.extracted, "deleter": self.deleted, "acl": self.acl}


_UNITS = {"s": 1, "m": 60, "h": 3600}


def parse_duration(value: str) -> float:
    """'30s' / '2m' / '1h' / '45' (seconds) -> seconds."""
    v = value.strip().lower()
    if v and v[-1] in _UNITS:
        return float(v[:-1]) * _UNITS[v[-1]]
    return float(v)


# what /readyz can check
DEPENDENCIES = frozenset({"postgres", "elasticsearch", "redis", "kafka", "storage", "embedder"})

# Kafka drops a consumer that doesn't poll for this long and redelivers its
# message elsewhere, so one message's handling must always finish well within it.
KAFKA_MAX_POLL_INTERVAL_S = 900


@dataclass(frozen=True)
class RetryTier:
    """A delayed-retry topic: messages wait `delay_s` there, then go back to their stage."""
    label: str  # "30s"
    delay_s: float

    @property
    def topic(self) -> str:
        return f"files.retry.{self.label}"


def parse_retry_tiers(value: str) -> tuple[RetryTier, ...]:
    """'30s,2m,10m' -> tiers in order. Empty -> no delayed retries (straight to DLQ)."""
    tiers = []
    for label in (p.strip() for p in value.split(",")):
        if not label:
            continue
        if not all(ch.isalnum() for ch in label):
            raise ValueError(f"retry tier {label!r}: use durations like 30s, 2m, 1h")
        tiers.append(RetryTier(label, parse_duration(label)))
    if any(b.delay_s < a.delay_s for a, b in pairwise(tiers)):
        raise ValueError("retry tiers must not get shorter: " + value)
    return tuple(tiers)


@dataclass(frozen=True)
class RateLimit:
    """Token bucket: `burst` tokens, refilled at `per_minute`/60 tokens per second."""
    per_minute: float
    burst: int

    @property
    def refill_per_s(self) -> float:
        return self.per_minute / 60.0


def _parse_limit(value: str) -> RateLimit:
    """'30/10' -> 30 per minute, burst 10."""
    rate, _, burst = value.partition("/")
    return RateLimit(per_minute=float(rate), burst=int(burst or rate))


@dataclass(frozen=True)
class RateLimits:
    # per user
    upload_user: RateLimit = RateLimit(per_minute=30, burst=10)
    search_user: RateLimit = RateLimit(per_minute=120, burst=30)
    read_user: RateLimit = RateLimit(per_minute=600, burst=100)  # status / download / delete
    ask_user: RateLimit = RateLimit(per_minute=10, burst=5)  # LLM calls cost money
    # per tenant (caps a tenant with many users)
    upload_tenant: RateLimit = RateLimit(per_minute=600, burst=100)
    search_tenant: RateLimit = RateLimit(per_minute=3000, burst=300)
    read_tenant: RateLimit = RateLimit(per_minute=10000, burst=1000)
    ask_tenant: RateLimit = RateLimit(per_minute=300, burst=50)
    # per client IP, checked *before* the token is verified (see api.ip_guard)
    ip: RateLimit = RateLimit(per_minute=1200, burst=200)  # everything from one address
    ip_auth_fail: RateLimit = RateLimit(per_minute=10, burst=20)  # 401s: bad/expired/forged tokens

    def for_route(self, name: str) -> tuple[RateLimit, RateLimit]:
        return getattr(self, f"{name}_user"), getattr(self, f"{name}_tenant")

    @classmethod
    def from_env(cls) -> "RateLimits":
        d = cls()
        kw = {}
        for f in ("upload_user", "search_user", "read_user", "ask_user",
                  "upload_tenant", "search_tenant", "read_tenant", "ask_tenant", "ip", "ip_auth_fail"):
            raw = os.environ.get(f"RATE_{f.upper()}")
            kw[f] = _parse_limit(raw) if raw else getattr(d, f)
        return cls(**kw)


@dataclass(frozen=True)
class Settings:
    # buckets
    untrusted_bucket: str = "uploads-untrusted"
    clean_bucket: str = "uploads-clean"
    quarantine_bucket: str = "uploads-quarantine"
    artifacts_bucket: str = "uploads-artifacts"   # extracted text (ADR 70: apart from what users download)

    # upload limits
    max_file_bytes: int = 100 * 1024 * 1024
    multipart_threshold: int = 16 * 1024 * 1024
    part_size: int = 16 * 1024 * 1024
    presign_ttl_s: int = 900
    pending_ttl_s: int = 24 * 3600
    # housekeeping aborts multipart uploads older than this (orphans: e.g. the
    # database write failed after the upload was created). Longer than
    # pending_ttl_s, so an upload that can still be resumed is never cut off.
    multipart_max_age_s: int = 26 * 3600
    tenant_quota_bytes: int = 10 * 1024 * 1024 * 1024
    max_pages: int = 2000

    # chunking
    chunk_words: int = 300
    chunk_overlap: int = 50
    ocr_min_chars_per_page: int = 50
    # OCR stops after this long per file and keeps the pages it has; a long scan
    # must finish within STUCK_AFTER_S and Kafka's poll interval
    ocr_budget_s: int = 600

    # worker behaviour: a failing message gets `quick_retries` immediate retries
    # (blips; keep under a second or two: the partition waits), then goes through
    # the delayed retry tiers (other topics; the partition moves on), then DLQ.
    quick_retries: int = 2
    quick_backoff_s: float = 0.2
    retry_tiers: tuple[RetryTier, ...] = field(default_factory=lambda: parse_retry_tiers("30s,2m,10m"))
    reconcile_after_s: int = 600

    # extraction sandbox
    extract_timeout_s: int = 60
    extract_mem_bytes: int = 1024 * 1024 * 1024
    extract_socket: str = ""  # the `extractor` service: a Unix socket path or tcp://host:port; empty: a subprocess

    # infra endpoints
    s3_endpoint: str = "http://localhost:8333"
    s3_public_endpoint: str = "http://localhost:8333"
    s3_download_endpoint: str = ""  # separate origin for downloads; empty -> s3_public_endpoint
    s3_access_key: str = "devkey"
    s3_secret_key: str = field(default="devsecret", repr=False)  # a secret, or holds one: never printed
    s3_region: str = "us-east-1"
    kafka_bootstrap: str = "localhost:19092"
    # this service's own Kafka login (SCRAM) and the CA of the brokers' TLS; PLAINTEXT and none: compose, as before
    kafka_security_protocol: str = "PLAINTEXT"   # PLAINTEXT | SASL_PLAINTEXT | SASL_SSL
    kafka_sasl_mechanism: str = "SCRAM-SHA-512"
    kafka_username: str = ""
    kafka_password: str = field(default="", repr=False)  # a secret, or holds one: never printed
    kafka_ca_cert: str = ""
    # holds the password: never printed (repr=False, like every secret here)
    database_url: str = field(default="postgresql://postgres:dev@localhost:5432/search", repr=False)
    # a replica (or any instance) for the reads that tolerate its lag: the audit reader, usage, tenant stats; empty:
    # the primary (DATABASE_URL). Holds a password: never printed.
    database_read_url: str = field(default="", repr=False)
    # `db-roles` only (giodat/db_roles.py): the passwords of the logins it creates (set once, never reset)
    db_owner_password: str = field(default="", repr=False)  # a secret, or holds one: never printed
    db_app_password: str = field(default="", repr=False)  # a secret, or holds one: never printed
    es_url: str = "http://localhost:9200"
    es_index_alias: str = "chunks"
    # this service's own Elasticsearch user (invariant 7b); both empty when security is off (compose)
    es_username: str = ""
    es_password: str = field(default="", repr=False)  # a secret, or holds one: never printed
    # the CA that signed Elasticsearch's certificate (https ES_URL, a private CA like ECK's); empty: the system's
    es_ca_cert: str = ""
    clamd_host: str = "localhost"
    clamd_port: int = 3310
    upload_method: str = "post"  # "post" (size-enforcing policy) | "put" (stores without POST policy)
    s3_sign_checksum: bool = False  # True on AWS S3; SeaweedFS support varies
    s3_connect_timeout_s: int = 5
    s3_read_timeout_s: int = 30
    db_pool_max: int = 10
    db_pool_timeout_s: float = 5.0
    db_statement_timeout_ms: int = 5000
    es_timeout_s: float = 30.0
    es_search_timeout_s: float = 5.0
    # route chunks to shards by tenant: each search reads one shard group instead of all.
    # Only on an index built for it (README: "Elasticsearch routing by tenant"); turning it on for an
    # existing multi-shard index duplicates and hides documents.
    es_route_by_tenant: bool = False
    api_threads: int = 64
    # API surface: interactive docs + OpenAPI JSON only where wanted (dev);
    # Prometheus metrics on a separate, internal port (METRICS_PORT)
    api_docs_enabled: bool = False
    metrics_on_api_port: bool = False
    metrics_port: int = 9100
    # logs: level, and JSON lines (`json`) or plain text (`text`, for a terminal)
    log_level: str = "INFO"
    log_format: str = "json"
    # OCR of scanned pages in the extract worker: `tesseract` (in the extractor sandbox) or `none`
    ocr: str = "none"
    # Elasticsearch's refresh on every write: `false` (production), `true` or `wait_for` (tests that search right
    # after indexing)
    es_refresh: str = "false"
    # `migrate`'s directory of NNN_name.sql files; empty: the repo's migrations/ (migrate --dir overrides both)
    migrations_dir: str = ""
    # readiness (/readyz): dependencies that make this instance unready when down.
    # Others are reported as "degraded" but keep it in the load balancer: they're
    # shared by every instance, so failing on them turns e.g. an Elasticsearch
    # outage (search down) into a whole-API outage (uploads, downloads down too).
    ready_required: tuple[str, ...] = ("postgres",)
    ready_timeout_s: float = 1.0
    ready_cache_s: float = 2.0
    # search fan-out: keyword query, embedding + vector query, facet queries in parallel
    search_parallelism: int = 16
    facet_files_per_bucket: int = 200
    # proxies/load balancers whose X-Forwarded-For we trust for the client IP (CIDRs).
    # Include the web apps (they forward the browser's IP), or every user behind
    # them shares one per-IP bucket.
    trusted_proxies: tuple[str, ...] = ()
    # callers never limited per IP (internal jobs, a BFF that can't forward client IPs);
    # per-user/tenant limits still apply to them after authentication
    ip_limit_exempt: tuple[str, ...] = ()

    # auth
    auth_mode: str = "jwt"  # "jwt" | "dev-headers" (local only)
    # dev-headers trusts X-User-Id / X-Tenant-Id from anyone: a second, explicit switch, so one
    # stray AUTH_MODE can't turn a deployment into "anyone is anyone" (like the web apps' dev login)
    allow_insecure_dev_headers: bool = False
    jwt_jwks_url: str = ""
    jwt_secret: str = field(default="", repr=False)  # a secret, or holds one: never printed
    jwt_algorithms: str = "RS256"
    jwt_issuer: str = ""
    jwt_audience: str = ""
    jwt_tenant_claim: str = "tenant_id"
    # prepended to `sub`: user ids from a second IdP (the staff IdP on api-internal) can't
    # collide with customers' ones, which would lock one of them out (a user id is bound to one tenant)
    jwt_subject_prefix: str = ""
    jwt_leeway_s: int = 30
    # a token's `email` is trusted only with `email_verified: true` (sharing finds people by email).
    # false: also when the IdP doesn't send the claim (e.g. Microsoft Entra ID); never when it's false
    jwt_require_email_verified: bool = True

    # rate limiting
    redis_url: str = field(default="redis://localhost:6379/0", repr=False)  # a secret, or holds one: never printed
    rate_limit_backend: str = "redis"  # "redis" | "memory" | "off"
    rate_limit_fail_open: bool = True
    rate_limits: RateLimits = field(default_factory=RateLimits)

    # reconciliation / housekeeping
    stuck_after_s: int = 900
    max_stage_attempts: int = 3
    outbox_retention_s: int = 7 * 24 * 3600
    idempotency_ttl_s: int = 24 * 3600

    # ask your documents
    llm_backend: str = "extractive"  # "anthropic" | "ollama" (a local model) | "extractive" (no LLM at all)
    anthropic_api_key: str = field(default="", repr=False)  # a secret, or holds one: never printed
    anthropic_model: str = "claude-sonnet-5-5"
    ollama_url: str = "http://ollama:11434"  # docker-compose.ollama.yml's service
    ollama_model: str = "ministral-3:3b"
    # an Ollama behind an API gateway (kind: deploy/llm, an outside service like Claude's API): its bearer key, and the
    # CA its HTTPS certificate is signed by (empty: the system's)
    ollama_api_key: str = field(default="", repr=False)
    ollama_ca_cert: str = ""
    llm_max_tokens: int = 800
    llm_timeout_s: float = 30.0
    # LLM calls in flight per API process; beyond it /v1/ask answers 503 at once. Each call holds
    # an API thread for up to LLM_TIMEOUT_S, so without a cap slow LLM calls take every thread and
    # uploads, search and downloads queue behind them. 0 = automatic: a quarter of API_THREADS,
    # at most 16 (16 with the default 64 threads). Set explicitly, it must stay below API_THREADS.
    ask_max_concurrent: int = 0
    ask_max_chunks: int = 8
    ask_max_context_chars: int = 12_000

    # audit
    audit_retention_s: int = 400 * 24 * 3600  # ~13 months
    audit_record_searches: bool = True
    jwt_admin_role: str = "tenant_admin"  # value in the token's `roles` claim
    jwt_platform_admin_role: str = "platform_admin"
    # serve /v1/platform/* (cross-tenant operator API) only from an internal instance
    platform_api_enabled: bool = False
    # billing (ADR 53): the first period closed and billed, 'YYYY-MM' (the first full month after release);
    # empty: billing off, nothing closes
    billing_first_period: str = ""
    # where closed periods are pushed: "" (none: they wait, metered) or "file" (BILLING_EXPORT_PATH, the lab's stand-in
    # for a provider); a real provider is one adapter more
    billing_provider: str = ""
    billing_export_path: str = "billing/reports.jsonl"
    billing_retention_s: int = 315_576_000   # 10 years: closed periods and adjustments (accounting rules, ~7-10 years)
    # distributed tracing (OpenTelemetry, ADR 48): OTLP over HTTP to a collector or Jaeger; empty: off
    otel_exporter_otlp_endpoint: str = ""

    # identity cache: suspensions/deactivations take effect within this window
    identity_cache_ttl_s: float = 30.0
    last_seen_resolution_s: float = 300.0
    embedder: str = "hashing"  # "hashing" | "http" (an embedding service)
    embedding_dims: int = 384
    embedding_url: str = ""  # EMBEDDER=http: text-embeddings-inference
    embedding_model: str = "intfloat/multilingual-e5-small"  # what the service runs; recorded with the index
    embedding_query_prefix: str = ""  # asymmetric models, e.g. e5: "query: " / "passage: "
    embedding_document_prefix: str = ""
    embedding_timeout_s: float = 60  # a batch of chunks (worker-index, reindex)
    embedding_query_timeout_s: float = 2  # a search query; then search answers keyword-only
    embed_budget_s: int = 600  # per file; the rest of a huge file is indexed keyword-only

    topics: Topics = field(default_factory=Topics)

    def __post_init__(self) -> None:
        if self.audit_retention_s < AUDIT_RETENTION_MIN_S:
            raise ValueError(f"AUDIT_RETENTION_S {self.audit_retention_s}: at least {AUDIT_RETENTION_MIN_S} (365 days; "
                             "Postgres refuses to purge younger audit rows)")
        # a misspelt choice would mean no OCR or plain-text logs silently, or fail later (the first write, the logging
        # setup): refuse it at start
        for name, value, allowed in (("OCR", self.ocr, ("none", "tesseract")),
                                     ("LOG_FORMAT", self.log_format, ("json", "text")),
                                     ("LOG_LEVEL", self.log_level, ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")),
                                     ("ES_REFRESH", self.es_refresh, ("false", "true", "wait_for"))):
            if value not in allowed:
                raise ValueError(f"{name} {value!r}: one of {', '.join(allowed)}")
        # what answers ask must be usable at start: found at the first question, that request would be a 500
        if self.llm_backend not in ("anthropic", "ollama", "extractive"):
            raise ValueError(f"LLM_BACKEND {self.llm_backend!r}: anthropic, ollama or extractive")
        if self.llm_backend == "anthropic" and not self.anthropic_api_key:
            raise ValueError("ANTHROPIC_API_KEY is required for LLM_BACKEND=anthropic")
        if self.llm_backend == "ollama" and not self.ollama_url.startswith(("http://", "https://")):
            raise ValueError("OLLAMA_URL must be the Ollama server's http(s) URL for LLM_BACKEND=ollama")
        if self.llm_backend == "ollama" and not self.ollama_model:
            raise ValueError("OLLAMA_MODEL is required for LLM_BACKEND=ollama")
        if self.billing_provider not in ("", "file"):
            raise ValueError(f"BILLING_PROVIDER {self.billing_provider!r}: empty (none) or file")
        if bool(self.es_username) != bool(self.es_password):
            raise ValueError("ES_USERNAME and ES_PASSWORD go together: set both or neither")
        if self.es_ca_cert and not os.path.isfile(self.es_ca_cert):
            raise ValueError(f"ES_CA_CERT {self.es_ca_cert!r}: no such file")
        if self.ollama_api_key and not self.ollama_url.startswith("https://"):   # a key travels over TLS only
            raise ValueError("OLLAMA_API_KEY needs an https:// OLLAMA_URL: never send the key in plain text")
        if self.ollama_ca_cert and not os.path.isfile(self.ollama_ca_cert):
            raise ValueError(f"OLLAMA_CA_CERT {self.ollama_ca_cert!r}: no such file")
        if self.kafka_security_protocol not in ("PLAINTEXT", "SASL_PLAINTEXT", "SASL_SSL"):
            raise ValueError(f"KAFKA_SECURITY_PROTOCOL {self.kafka_security_protocol!r}: "
                             "PLAINTEXT, SASL_PLAINTEXT or SASL_SSL")
        sasl = self.kafka_security_protocol.startswith("SASL_")
        if sasl and not (self.kafka_username and self.kafka_password):
            raise ValueError("KAFKA_USERNAME and KAFKA_PASSWORD are required with SASL")
        if not sasl and (self.kafka_username or self.kafka_password):
            raise ValueError("KAFKA_USERNAME / KAFKA_PASSWORD set but KAFKA_SECURITY_PROTOCOL is not SASL_*")
        if self.kafka_ca_cert and not os.path.isfile(self.kafka_ca_cert):
            raise ValueError(f"KAFKA_CA_CERT {self.kafka_ca_cert!r}: no such file")
        # The reconciler re-publishes files stuck for stuck_after_s. If a retry
        # could still be waiting in a tier by then, the file would get a second,
        # parallel retry chain. Keep the whole retry window inside it.
        window = sum(t.delay_s for t in self.retry_tiers)
        if window >= self.stuck_after_s:
            raise ValueError(f"retry tiers add up to {window:.0f}s, which must be less than "
                             f"STUCK_AFTER_S ({self.stuck_after_s}s): shorten RETRY_TIERS or raise STUCK_AFTER_S")
        quick_wait = self.quick_backoff_s * (2 ** self.quick_retries - 1)
        if quick_wait > 5:
            raise ValueError(f"quick retries would hold a partition for {quick_wait:.1f}s; "
                             "keep QUICK_RETRIES/QUICK_BACKOFF_S small and rely on RETRY_TIERS")
        # extraction + OCR run in one handler call: leave room for indexing and commit
        limit = min(self.stuck_after_s, KAFKA_MAX_POLL_INTERVAL_S)
        if not 0 < self.ocr_budget_s + self.extract_timeout_s < limit:
            raise ValueError(f"OCR_BUDGET_S + EXTRACT_TIMEOUT_S ({self.ocr_budget_s + self.extract_timeout_s}s) "
                             f"must be positive and below STUCK_AFTER_S and Kafka's poll interval ({limit}s)")
        # the budget is checked between batches: one more batch (EMBEDDING_TIMEOUT_S) can run past it
        if not 0 < self.embed_budget_s + self.embedding_timeout_s < limit:
            total = self.embed_budget_s + self.embedding_timeout_s
            raise ValueError(f"EMBED_BUDGET_S + EMBEDDING_TIMEOUT_S ({total:.0f}s) must be positive "
                             f"and below STUCK_AFTER_S and Kafka's poll interval ({limit}s)")
        if self.auth_mode == "dev-headers" and not self.allow_insecure_dev_headers:
            raise ValueError("AUTH_MODE=dev-headers trusts identity headers from anyone; "
                             "set ALLOW_INSECURE_DEV_HEADERS=true too (local development only)")
        if self.auth_mode == "jwt" and self.jwt_jwks_url and not (self.jwt_issuer and self.jwt_audience):
            # an IdP's keys can sign for many issuers and apps (Entra's common keys sign every Entra tenant)
            raise ValueError("JWT_JWKS_URL needs JWT_ISSUER and JWT_AUDIENCE: without them, any token "
                             "the IdP's keys signed would be accepted")
        if self.embedder not in ("hashing", "http"):
            raise ValueError(f"EMBEDDER: unknown {self.embedder!r}; use hashing or http")
        if self.embedder == "http" and not self.embedding_url:
            raise ValueError("EMBEDDER=http needs EMBEDDING_URL")
        if len({t.topic for t in self.retry_tiers}) != len(self.retry_tiers):
            raise ValueError("retry tiers must be distinct")
        if self.multipart_max_age_s <= self.pending_ttl_s:
            raise ValueError("MULTIPART_MAX_AGE_S must be longer than PENDING_TTL_S, or the sweep would abort "
                             "uploads that can still be resumed")
        if self.ask_max_concurrent and not 0 < self.ask_max_concurrent < self.api_threads:
            raise ValueError(f"ASK_MAX_CONCURRENT ({self.ask_max_concurrent}) must be at least 1 and below "
                             f"API_THREADS ({self.api_threads}), or LLM calls can still take every API thread")
        unknown = set(self.ready_required) - DEPENDENCIES
        if unknown:
            raise ValueError(f"READY_REQUIRED: unknown {sorted(unknown)}; choose from {sorted(DEPENDENCIES)}")
        import ipaddress
        for cidr in (*self.trusted_proxies, *self.ip_limit_exempt):
            ipaddress.ip_network(cidr, strict=False)  # ValueError on typos

    @property
    def llm_slots(self) -> int:
        """Concurrent LLM calls per API process (ASK_MAX_CONCURRENT, or derived from API_THREADS)."""
        return self.ask_max_concurrent or max(1, min(16, self.api_threads // 4))

    def kafka_client_config(self) -> dict[str, str]:
        """librdkafka's security settings for every client this service makes (producer, consumers)."""
        conf = {"security.protocol": self.kafka_security_protocol}
        if self.kafka_security_protocol.startswith("SASL_"):
            conf |= {"sasl.mechanisms": self.kafka_sasl_mechanism, "sasl.username": self.kafka_username,
                     "sasl.password": self.kafka_password}
        if self.kafka_ca_cert:
            conf["ssl.ca.location"] = self.kafka_ca_cert
        return conf

    @property
    def stage_topics(self) -> frozenset[str]:
        """Topics the retrier may send messages back to: the ones a consumer worker reads."""
        return frozenset(self.topics.consumers.values())

    @classmethod
    def from_env(cls) -> "Settings":
        d = cls()
        return cls(
            untrusted_bucket=_env("UNTRUSTED_BUCKET", d.untrusted_bucket),
            clean_bucket=_env("CLEAN_BUCKET", d.clean_bucket),
            quarantine_bucket=_env("QUARANTINE_BUCKET", d.quarantine_bucket),
            artifacts_bucket=_env("ARTIFACTS_BUCKET", d.artifacts_bucket),
            max_file_bytes=_env_int("MAX_FILE_BYTES", d.max_file_bytes),
            multipart_threshold=_env_int("MULTIPART_THRESHOLD", d.multipart_threshold),
            part_size=_env_int("PART_SIZE", d.part_size),
            presign_ttl_s=_env_int("PRESIGN_TTL_S", d.presign_ttl_s),
            pending_ttl_s=_env_int("PENDING_TTL_S", d.pending_ttl_s),
            multipart_max_age_s=_env_int("MULTIPART_MAX_AGE_S", d.multipart_max_age_s),
            tenant_quota_bytes=_env_int("TENANT_QUOTA_BYTES", d.tenant_quota_bytes),
            chunk_words=_env_int("CHUNK_WORDS", d.chunk_words),
            chunk_overlap=_env_int("CHUNK_OVERLAP", d.chunk_overlap),
            quick_retries=_env_int("QUICK_RETRIES", d.quick_retries),
            quick_backoff_s=float(_env("QUICK_BACKOFF_S", str(d.quick_backoff_s))),
            retry_tiers=parse_retry_tiers(os.environ["RETRY_TIERS"]) if "RETRY_TIERS" in os.environ
            else d.retry_tiers,
            reconcile_after_s=_env_int("RECONCILE_AFTER_S", d.reconcile_after_s),
            extract_timeout_s=_env_int("EXTRACT_TIMEOUT_S", d.extract_timeout_s),
            extract_mem_bytes=_env_int("EXTRACT_MEM_BYTES", d.extract_mem_bytes),
            extract_socket=_env("EXTRACT_SOCKET", d.extract_socket),
            ocr_budget_s=_env_int("OCR_BUDGET_S", d.ocr_budget_s),
            s3_endpoint=_env("S3_ENDPOINT", d.s3_endpoint),
            s3_public_endpoint=_env("S3_PUBLIC_ENDPOINT", d.s3_public_endpoint),
            s3_download_endpoint=_env("S3_DOWNLOAD_ENDPOINT", d.s3_download_endpoint),
            s3_access_key=_env("S3_ACCESS_KEY", d.s3_access_key),
            s3_secret_key=_env("S3_SECRET_KEY", d.s3_secret_key),
            s3_region=_env("S3_REGION", d.s3_region),
            kafka_bootstrap=_env("KAFKA_BOOTSTRAP", d.kafka_bootstrap),
            kafka_security_protocol=_env("KAFKA_SECURITY_PROTOCOL", d.kafka_security_protocol),
            kafka_sasl_mechanism=_env("KAFKA_SASL_MECHANISM", d.kafka_sasl_mechanism),
            kafka_username=_env("KAFKA_USERNAME", d.kafka_username),
            kafka_password=_env("KAFKA_PASSWORD", d.kafka_password),
            kafka_ca_cert=_env("KAFKA_CA_CERT", d.kafka_ca_cert),
            database_url=_env("DATABASE_URL", d.database_url),
            database_read_url=_env("DATABASE_READ_URL", d.database_read_url),
            db_owner_password=_env("DB_OWNER_PASSWORD", d.db_owner_password),
            db_app_password=_env("DB_APP_PASSWORD", d.db_app_password),
            es_url=_env("ES_URL", d.es_url),
            es_index_alias=_env("ES_INDEX_ALIAS", d.es_index_alias),
            es_username=_env("ES_USERNAME", d.es_username),
            es_password=_env("ES_PASSWORD", d.es_password),
            es_ca_cert=_env("ES_CA_CERT", d.es_ca_cert),
            clamd_host=_env("CLAMD_HOST", d.clamd_host),
            clamd_port=_env_int("CLAMD_PORT", d.clamd_port),
            upload_method=_env("UPLOAD_METHOD", d.upload_method),
            s3_sign_checksum=_env("S3_SIGN_CHECKSUM", "false").lower() in ("1", "true", "yes"),
            s3_connect_timeout_s=_env_int("S3_CONNECT_TIMEOUT_S", d.s3_connect_timeout_s),
            s3_read_timeout_s=_env_int("S3_READ_TIMEOUT_S", d.s3_read_timeout_s),
            db_pool_max=_env_int("DB_POOL_MAX", d.db_pool_max),
            db_pool_timeout_s=float(_env("DB_POOL_TIMEOUT_S", str(d.db_pool_timeout_s))),
            db_statement_timeout_ms=_env_int("DB_STATEMENT_TIMEOUT_MS", d.db_statement_timeout_ms),
            es_timeout_s=float(_env("ES_TIMEOUT_S", str(d.es_timeout_s))),
            es_search_timeout_s=float(_env("ES_SEARCH_TIMEOUT_S", str(d.es_search_timeout_s))),
            es_route_by_tenant=_env_bool("ES_ROUTE_BY_TENANT", d.es_route_by_tenant),
            api_threads=_env_int("API_THREADS", d.api_threads),
            api_docs_enabled=_env_bool("API_DOCS_ENABLED", d.api_docs_enabled),
            metrics_on_api_port=_env_bool("METRICS_ON_API_PORT", d.metrics_on_api_port),
            metrics_port=_env_int("METRICS_PORT", d.metrics_port),
            log_level=_env("LOG_LEVEL", d.log_level),
            log_format=_env("LOG_FORMAT", d.log_format),
            ocr=_env("OCR", d.ocr),
            es_refresh=_env("ES_REFRESH", d.es_refresh),
            migrations_dir=_env("MIGRATIONS_DIR", d.migrations_dir),
            ready_required=_env_list("READY_REQUIRED", d.ready_required),
            ready_timeout_s=float(_env("READY_TIMEOUT_S", str(d.ready_timeout_s))),
            ready_cache_s=float(_env("READY_CACHE_S", str(d.ready_cache_s))),
            search_parallelism=_env_int("SEARCH_PARALLELISM", d.search_parallelism),
            facet_files_per_bucket=_env_int("FACET_FILES_PER_BUCKET", d.facet_files_per_bucket),
            trusted_proxies=_env_list("TRUSTED_PROXIES", d.trusted_proxies),
            ip_limit_exempt=_env_list("IP_LIMIT_EXEMPT", d.ip_limit_exempt),
            auth_mode=_env("AUTH_MODE", d.auth_mode),
            allow_insecure_dev_headers=_env_bool("ALLOW_INSECURE_DEV_HEADERS", d.allow_insecure_dev_headers),
            jwt_jwks_url=_env("JWT_JWKS_URL", d.jwt_jwks_url),
            jwt_secret=_env("JWT_SECRET", d.jwt_secret),
            jwt_algorithms=_env("JWT_ALGORITHMS", d.jwt_algorithms),
            jwt_issuer=_env("JWT_ISSUER", d.jwt_issuer),
            jwt_audience=_env("JWT_AUDIENCE", d.jwt_audience),
            jwt_tenant_claim=_env("JWT_TENANT_CLAIM", d.jwt_tenant_claim),
            jwt_subject_prefix=_env("JWT_SUBJECT_PREFIX", d.jwt_subject_prefix),
            jwt_leeway_s=_env_int("JWT_LEEWAY_S", d.jwt_leeway_s),
            jwt_require_email_verified=_env_bool("JWT_REQUIRE_EMAIL_VERIFIED", d.jwt_require_email_verified),
            redis_url=_env("REDIS_URL", d.redis_url),
            rate_limit_backend=_env("RATE_LIMIT_BACKEND", d.rate_limit_backend),
            rate_limit_fail_open=_env("RATE_LIMIT_FAIL_OPEN", "true").lower() in ("1", "true", "yes"),
            rate_limits=RateLimits.from_env(),
            stuck_after_s=_env_int("STUCK_AFTER_S", d.stuck_after_s),
            audit_retention_s=_env_int("AUDIT_RETENTION_S", d.audit_retention_s),
            llm_backend=_env("LLM_BACKEND", "anthropic" if os.environ.get("ANTHROPIC_API_KEY") else d.llm_backend),
            anthropic_api_key=_env("ANTHROPIC_API_KEY", d.anthropic_api_key),
            anthropic_model=_env("ANTHROPIC_MODEL", d.anthropic_model),
            ollama_url=_env("OLLAMA_URL", d.ollama_url),
            ollama_model=_env("OLLAMA_MODEL", d.ollama_model),
            ollama_api_key=_env("OLLAMA_API_KEY", d.ollama_api_key),
            ollama_ca_cert=_env("OLLAMA_CA_CERT", d.ollama_ca_cert),
            llm_max_tokens=_env_int("LLM_MAX_TOKENS", d.llm_max_tokens),
            llm_timeout_s=float(_env("LLM_TIMEOUT_S", str(d.llm_timeout_s))),
            ask_max_concurrent=_env_int("ASK_MAX_CONCURRENT", d.ask_max_concurrent),
            ask_max_chunks=_env_int("ASK_MAX_CHUNKS", d.ask_max_chunks),
            ask_max_context_chars=_env_int("ASK_MAX_CONTEXT_CHARS", d.ask_max_context_chars),
            audit_record_searches=_env("AUDIT_RECORD_SEARCHES", "true").lower() in ("1", "true", "yes"),
            jwt_admin_role=_env("JWT_ADMIN_ROLE", d.jwt_admin_role),
            jwt_platform_admin_role=_env("JWT_PLATFORM_ADMIN_ROLE", d.jwt_platform_admin_role),
            platform_api_enabled=_env("PLATFORM_API_ENABLED", "false").lower() in ("1", "true", "yes"),
            otel_exporter_otlp_endpoint=_env("OTEL_EXPORTER_OTLP_ENDPOINT", d.otel_exporter_otlp_endpoint),
            billing_first_period=_env("BILLING_FIRST_PERIOD", d.billing_first_period),
            billing_retention_s=_env_int("BILLING_RETENTION_S", d.billing_retention_s),
            billing_provider=_env("BILLING_PROVIDER", d.billing_provider),
            billing_export_path=_env("BILLING_EXPORT_PATH", d.billing_export_path),
            max_stage_attempts=_env_int("MAX_STAGE_ATTEMPTS", d.max_stage_attempts),
            embedder=_env("EMBEDDER", d.embedder),
            embedding_dims=_env_int("EMBEDDING_DIMS", d.embedding_dims),
            embedding_url=_env("EMBEDDING_URL", d.embedding_url),
            embedding_model=_env("EMBEDDING_MODEL", d.embedding_model),
            embedding_query_prefix=_env("EMBEDDING_QUERY_PREFIX", d.embedding_query_prefix),
            embedding_document_prefix=_env("EMBEDDING_DOCUMENT_PREFIX", d.embedding_document_prefix),
            embedding_timeout_s=float(_env("EMBEDDING_TIMEOUT_S", str(d.embedding_timeout_s))),
            embedding_query_timeout_s=float(_env("EMBEDDING_QUERY_TIMEOUT_S", str(d.embedding_query_timeout_s))),
            embed_budget_s=_env_int("EMBED_BUDGET_S", d.embed_budget_s),
        )
