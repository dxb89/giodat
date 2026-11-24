"""Wiring: build services from settings with real or in-memory adapters."""
from __future__ import annotations

import time
from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING, Any, Callable, Optional, Sequence

from .config import Settings
from .domain import STAGE_INPUT
from .finalizer import Finalizer, Housekeeper, OrphanSweep, OutboxRelay, Reconciler
from .identity import IdentityService
from .messages import is_purge
from .outage import OutageWatch, Ping, stale_after_s
from .pipeline import ExtractStage, IndexStage, ScanStage
from .search import SearchService
from .sharing import ShareService
from .uploads import UploadService

if TYPE_CHECKING:  # for annotations only
    from .ports import Consumer

# Kafka keeps each group's offsets by name (a renamed group starts over); alerts.yml matches the prefix
GROUP_PREFIX = "giodat-"


@dataclass
class Container:
    """Lazily builds adapters so each process only connects to what it uses."""

    settings: Settings
    memory: bool = False

    # ------------------------------------------------------------ adapters
    @cached_property
    def store(self):
        if self.memory:
            from .adapters.memory import MemoryObjectStore
            return MemoryObjectStore()
        from .adapters.s3 import S3ObjectStore
        s = self.settings
        return S3ObjectStore(s.s3_endpoint, s.s3_public_endpoint, s.s3_access_key, s.s3_secret_key,
                             s.s3_region, s.s3_connect_timeout_s, s.s3_read_timeout_s,
                             download_endpoint=s.s3_download_endpoint or None)

    @cached_property
    def repo(self):
        if self.memory:   # the doubles stand in for external systems; the repository is always Postgres (ADR 65)
            raise RuntimeError("a memory container takes its repository from the test (tests/conftest.py: container)")
        from .adapters.postgres import PostgresRepo
        s = self.settings
        return PostgresRepo(s.database_url, max_size=s.db_pool_max, pool_timeout_s=s.db_pool_timeout_s,
                            statement_timeout_ms=s.db_statement_timeout_ms, read_dsn=s.database_read_url)

    @cached_property
    def bus(self):
        if self.memory:
            from .adapters.memory import MemoryBus
            return MemoryBus()
        from .adapters.kafka import KafkaPublisher
        return KafkaPublisher(self.settings.kafka_bootstrap, self.settings.kafka_client_config())

    @cached_property
    def scanner(self):
        if self.memory:
            from .adapters.memory import FakeScanner
            return FakeScanner()
        from .adapters.clamav import ClamdScanner
        return ClamdScanner(self.settings.clamd_host, self.settings.clamd_port)

    @cached_property
    def extractor(self):
        from .adapters.extractors import LocalExtractor, SandboxedExtractor
        if self.memory:
            return LocalExtractor()
        s = self.settings
        return SandboxedExtractor(s.extract_timeout_s, s.extract_mem_bytes, s.extract_socket)

    @cached_property
    def ocr(self):
        if self.settings.ocr == "tesseract" and not self.memory:
            from .adapters.extractors import SandboxedOcr
            s = self.settings
            return SandboxedOcr(s.extract_timeout_s, s.extract_mem_bytes, s.extract_socket)
        from .adapters.memory import NullOcr
        return NullOcr()

    @cached_property
    def embedder(self):
        s = self.settings
        if s.embedder == "http" and not self.memory:
            from .adapters.embedder import HttpEmbedder
            return HttpEmbedder(s.embedding_url, s.embedding_model, s.embedding_dims, s.embedding_query_prefix,
                                s.embedding_document_prefix, timeout=s.embedding_timeout_s,
                                query_timeout=s.embedding_query_timeout_s)
        from .adapters.embedder import HashingEmbedder
        return HashingEmbedder(self.settings.embedding_dims)

    @cached_property
    def index(self):
        if self.memory:
            from .adapters.memory import MemorySearchIndex
            return MemorySearchIndex()
        return self.elastic_index(self.settings.es_index_alias, self.settings.es_route_by_tenant)

    def elastic_index(self, name: str, route_by_tenant: bool):
        """An Elasticsearch client for one index or alias (the app's alias, a reindex target), with this service's
        credentials: the one place that builds them."""
        from .adapters.elastic import ElasticIndex
        s = self.settings
        return ElasticIndex(s.es_url, name, refresh=s.es_refresh,
                            timeout=s.es_timeout_s, search_timeout=s.es_search_timeout_s,
                            route_by_tenant=route_by_tenant,
                            auth=(s.es_username, s.es_password) if s.es_username else None,
                            ca_cert=s.es_ca_cert or None)

    @cached_property
    def authenticator(self):
        from .auth import build_authenticator
        return build_authenticator(self.settings)

    @cached_property
    def rate_limiter(self):
        from .adapters.memory import MemoryRateLimiter, NoRateLimiter
        s = self.settings
        if s.rate_limit_backend == "off":
            return NoRateLimiter()
        if s.rate_limit_backend == "memory" or (self.memory and s.rate_limit_backend == "redis"):
            return MemoryRateLimiter()
        if s.rate_limit_backend == "redis":
            from .adapters.redis import RedisRateLimiter
            return RedisRateLimiter.from_url(s.redis_url, fail_open=s.rate_limit_fail_open)
        raise ValueError(f"unknown RATE_LIMIT_BACKEND {s.rate_limit_backend!r}")

    def consumer(self, group_id: str, topics: Sequence[str], clock: Optional[Callable[[], float]] = None):
        if self.memory:
            from .adapters.memory import MemoryConsumer
            return MemoryConsumer(self.bus, topics, clock=clock or time.time, group=group_id)
        from .adapters.kafka import KafkaConsumer
        return KafkaConsumer(self.settings.kafka_bootstrap, group_id, topics,
                             security=self.settings.kafka_client_config())

    @cached_property
    def ip_guard(self):
        from .ratelimit import IpGuard
        s = self.settings
        return IpGuard(self.rate_limiter, s.rate_limits.ip, s.rate_limits.ip_auth_fail,
                       trusted_proxies=s.trusted_proxies, exempt=s.ip_limit_exempt)

    def _embedder_ready(self, timeout: float) -> None:
        self.embedder.ping(timeout)
        if self.embedding_check.mismatch():  # the reason is logged; /readyz only says "not ok"
            raise RuntimeError("search index built with another embedding model")

    @cached_property
    def readiness(self):
        """/readyz checks (see health.py for which dependencies are required)."""
        from .health import Readiness
        s = self.settings
        checks = {
            "postgres": self.repo.ping,
            "elasticsearch": self.index.ping,
            "kafka": self.bus.ping,
            "storage": lambda timeout: self.store.ping(timeout, s.untrusted_bucket),
        }
        if s.database_read_url:  # a replica down degrades the audit log, usage and stats, nothing else
            checks["postgres_read"] = self.repo.ping_read
        if s.rate_limit_backend == "redis":
            checks["redis"] = self.rate_limiter.ping
        if hasattr(self.embedder, "ping"):
            checks["embedder"] = self._embedder_ready
        return Readiness(checks, s.ready_required, timeout_s=s.ready_timeout_s, cache_s=s.ready_cache_s)

    def stage_runner(self, name: str, consumer: Optional[Consumer] = None, **overrides: Any):
        """Consumer worker for a pipeline stage, with the configured retry policy."""
        from .worker import StageRunner
        topic, handler = self.stage(name)
        consumer = consumer or self.consumer(group_id=f"{GROUP_PREFIX}{name}", topics=[topic])
        s = self.settings
        kw: dict[str, Any] = {"retry_tiers": s.retry_tiers, "quick_retries": s.quick_retries,
                              "quick_backoff_s": s.quick_backoff_s}
        if name in STAGE_INPUT:  # pipeline stages: a dead letter counts as a failed attempt
            status = STAGE_INPUT[name]
            kw["on_dead_letter"] = lambda value: self.reconciler.count_dead_letter(status, value)
            kw["watch"] = OutageWatch(name, self.repo, self._stage_pings(name),
                                      stale_after=stale_after_s(self.settings))
        else:
            kw["watch"] = None  # deleter, acl: their failures never fail a file
        kw.update(overrides)
        return StageRunner(name, consumer, handler, self.bus, s.topics.dlq, **kw)

    def _stage_pings(self, name: str) -> dict[str, Ping]:
        """What a stage depends on, pinged when a message fails transiently. Storage is pinged on the
        bucket the stage reads: the ping is a HEAD, which needs Read, and its key may only write the
        others (extract's artifacts bucket): pinged there it would always "fail". The embedder isn't
        a dependency that stalls: without it files are indexed keyword-only."""
        s = self.settings
        buckets = {"scan": [s.untrusted_bucket], "extract": [s.clean_bucket], "index": [s.artifacts_bucket]}[name]
        own = {"scan": ("clamav", self.scanner.ping), "extract": ("extractor", self.extractor.ping),
               "index": ("elasticsearch", self.index.ping)}[name]

        def storage(timeout: float) -> None:
            for bucket in buckets:
                self.store.ping(timeout, bucket)
        return {"storage": storage, own[0]: own[1]}

    def retrier(self, consumer: Optional[Consumer] = None, **overrides: Any):
        """Sends messages from the retry tier topics back to their stage when due."""
        from .worker import RetryRelay
        s = self.settings
        consumer = consumer or self.consumer(group_id=f"{GROUP_PREFIX}retrier", topics=[t.topic for t in s.retry_tiers])
        return RetryRelay(consumer, self.bus, s.stage_topics, s.topics.dlq, **overrides)

    def dlq_replay(self):
        """The runbook's DLQ replay: reads files.dlq as its own group (and Kafka user), writes the stage topics."""
        from .worker import DlqReplay
        s = self.settings
        return DlqReplay(self.consumer(group_id=f"{GROUP_PREFIX}replay", topics=[s.topics.dlq]), self.bus,
                         s.stage_topics)

    # ------------------------------------------------------------ services
    @cached_property
    def finalizer(self) -> Finalizer:
        return Finalizer(self.settings, self.repo, self.store)

    @cached_property
    def uploads(self) -> UploadService:
        return UploadService(self.settings, self.repo, self.store, audit=self.audit)

    @cached_property
    def reconciler(self) -> Reconciler:
        return Reconciler(self.settings, self.repo, self.finalizer, kafka_ping=self.bus.ping)

    @cached_property
    def housekeeper(self) -> Housekeeper:
        return Housekeeper(self.settings, self.repo, usage=self.usage, store=self.store, billing=self.billing)

    @cached_property
    def orphan_sweep(self) -> OrphanSweep:
        return OrphanSweep(self.settings, self.repo, self.store, audit=self.audit)

    @cached_property
    def relay(self) -> OutboxRelay:
        return OutboxRelay(self.repo, self.bus)

    @cached_property
    def scan_stage(self) -> ScanStage:
        return ScanStage(self.settings, self.repo, self.store, self.scanner)

    @cached_property
    def extract_stage(self) -> ExtractStage:
        return ExtractStage(self.settings, self.repo, self.store, self.extractor, self.ocr)

    @cached_property
    def index_stage(self) -> IndexStage:
        return IndexStage(self.settings, self.repo, self.store, self.embedder, self.index,
                          check=self.embedding_check)

    @cached_property
    def search(self) -> SearchService:
        from concurrent.futures import ThreadPoolExecutor
        pool = ThreadPoolExecutor(max_workers=self.settings.search_parallelism, thread_name_prefix="search")
        return SearchService(self.index, self.embedder, directory=self.repo, audit=self.audit, pool=pool,
                             facet_files_per_bucket=self.settings.facet_files_per_bucket,
                             check=self.embedding_check)

    @cached_property
    def embedding_check(self):
        from .embedding_check import EmbeddingCheck
        return EmbeddingCheck(self.index, self.embedder)

    @cached_property
    def llm(self):
        from .adapters.llm import AnthropicLLM, ExtractiveLLM, OllamaLLM
        s = self.settings
        if self.memory or s.llm_backend == "extractive":
            return ExtractiveLLM()
        if s.llm_backend == "anthropic":
            return AnthropicLLM(s.anthropic_api_key, s.anthropic_model, s.llm_max_tokens, s.llm_timeout_s)
        return OllamaLLM(s.ollama_url, s.ollama_model, s.llm_max_tokens, s.llm_timeout_s,   # Settings allows only these
                         api_key=s.ollama_api_key, ca_cert=s.ollama_ca_cert)

    @cached_property
    def ask(self):
        from .adapters.llm import ExtractiveLLM
        from .ask import AskService
        # quoting the passages when the model is busy or down (none needed when that is already the backend)
        fallback = None if isinstance(self.llm, ExtractiveLLM) else ExtractiveLLM()
        return AskService(self.settings, self.search, self.llm, audit=self.audit, fallback=fallback)

    @cached_property
    def audit(self):
        from .audit import AuditService
        return AuditService(self.repo, record_searches=self.settings.audit_record_searches)

    @cached_property
    def identity(self) -> IdentityService:
        return IdentityService(self.settings, self.repo, invalidations=self.invalidations)

    @cached_property
    def invalidations(self):
        """The identity broadcast, over the deployment's Redis (the one the rate limits use); none in memory or
        without Redis (one process: its own cache, the TTL)."""
        if self.memory or self.settings.rate_limit_backend != "redis":
            return None
        from .adapters.redis import RedisInvalidations
        return RedisInvalidations.from_url(self.settings.redis_url)

    @cached_property
    def sharing(self) -> ShareService:
        return ShareService(self.settings, self.repo, audit=self.audit)

    @cached_property
    def usage(self):
        from .usage import UsageService
        return UsageService(self.repo)

    @cached_property
    def billing(self):
        from .billing import BillingService
        s = self.settings
        return BillingService(self.repo, self.repo, self.repo, self.usage, first_period=s.billing_first_period,
                              retention_s=s.billing_retention_s, audit=self.audit, provider=self.billing_provider)

    @cached_property
    def billing_provider(self):
        """Where closed periods are pushed (BILLING_PROVIDER): none, or the file stand-in."""
        s = self.settings
        if s.billing_provider == "file":   # Settings refuses any other name
            from .adapters.billing_file import FileBillingProvider
            return FileBillingProvider(s.billing_export_path)
        return None

    @cached_property
    def tenant_admin(self):
        from .admin import TenantAdmin
        return TenantAdmin(self.admin, self.repo, self.usage)

    @cached_property
    def platform_admin(self):
        from .admin import PlatformAdmin
        return PlatformAdmin(self.admin, self.repo, self.usage)

    @cached_property
    def admin(self):
        from .admin import AdminService
        return AdminService(self.settings, self.repo, self.identity, audit=self.audit)

    # ------------------------------------------------------------ stage table
    def stage(self, name: str):
        """(topic, handler) for each consumer worker (its topic: Topics.consumers)."""
        handlers = {
            "finalizer": lambda v: self.finalizer.handle_message(v),
            "scan": lambda v: self.scan_stage.handle(v),
            "extract": lambda v: self.extract_stage.handle(v),
            "index": lambda v: self.index_stage.handle(v),
            # the deleter's topic carries purge jobs too (messages.purge_message)
            "deleter": lambda v: (self.admin.purge_step(v) if is_purge(v) else self.index_stage.handle_deleted(v)),
            "acl": lambda v: self.index_stage.handle_acl(v),
        }
        topics = self.settings.topics.consumers
        if name not in topics:
            raise ValueError(f"unknown stage {name!r}; choose from {sorted(topics)}")
        return topics[name], handlers[name]
