import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from pgfixture import pg_admin, pg_app_dsn, pg_dsn, pg_pool_repo, pg_repo, pg_truncate  # noqa: E402,F401

from searchsvc.bootstrap import Container  # noqa: E402
from searchsvc.config import Settings, parse_retry_tiers  # noqa: E402
from searchsvc.domain import User  # noqa: E402


@pytest.fixture
def settings():
    return Settings(
        max_file_bytes=10_000_000,
        multipart_threshold=1000,
        part_size=400,
        tenant_quota_bytes=5_000_000,
        chunk_words=20,
        chunk_overlap=5,
        ocr_min_chars_per_page=5,
        reconcile_after_s=60,
        stuck_after_s=300,
        ocr_budget_s=180,  # + extract_timeout_s must fit inside stuck_after_s
        embed_budget_s=180,  # + embedding_timeout_s, likewise
        retry_tiers=parse_retry_tiers("10s,1m,3m"),  # must fit inside stuck_after_s
        max_stage_attempts=2,
        auth_mode="dev-headers",
        allow_insecure_dev_headers=True,
        rate_limit_backend="memory",
    )


# Every test that uses `c` runs against each repository backend: the in-memory
# reference implementation and the real Postgres adapter (via a temporary
# database, see pgfixture.py), so the two can't drift apart.
# SEARCHSVC_TEST_BACKENDS=memory runs only the fast variant.
BACKENDS = [b.strip() for b in os.environ.get("SEARCHSVC_TEST_BACKENDS", "memory,postgres").split(",") if b.strip()]


def pytest_configure(config):
    config.addinivalue_line("markers", "memory_only: inspects MemoryRepo internals; not run against Postgres")


@pytest.fixture(params=BACKENDS)
def backend(request):
    if request.param == "postgres" and request.node.get_closest_marker("memory_only"):
        pytest.skip("inspects MemoryRepo internals")
    return request.param


@pytest.fixture
def c(settings, backend, request):
    c = Container(settings, memory=True)  # memory storage, index, bus...
    if backend == "postgres":
        c.repo = request.getfixturevalue("pg_repo")  # ...but the real Postgres repository
    return c


@pytest.fixture
def alice():
    return User("alice", "acme")


@pytest.fixture
def bob():
    return User("bob", "acme")


@pytest.fixture
def mallory():
    return User("alice", "evilcorp")  # same user id, different tenant
