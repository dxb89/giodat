import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from pgfixture import audit_refused, pg_admin, pg_app_dsn, pg_dsn, pg_pool_repo, pg_repo, pg_truncate  # noqa: E402,F401

from giodat.bootstrap import Container  # noqa: E402
from giodat.config import Settings, parse_retry_tiers  # noqa: E402
from giodat.domain import User  # noqa: E402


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


# The memory doubles of the external systems (storage, bus, index, scanner, limiters, billing provider) and the real
# Postgres repository: a temporary database migrated with the real tool, emptied for each test (pgfixture.py).
# Invariant 9, ADR 65.
@pytest.fixture
def container(request):
    """Builds containers for a test: each with the memory doubles and the test's one Postgres repository."""
    repo = request.getfixturevalue("pg_repo")

    def make(settings: Settings) -> Container:
        c = Container(settings, memory=True)
        c.repo = repo
        return c
    return make


@pytest.fixture
def c(settings, container):
    return container(settings)


@pytest.fixture
def alice():
    return User("alice", "acme")


@pytest.fixture
def bob():
    return User("bob", "acme")


@pytest.fixture
def mallory():
    return User("alice", "evilcorp")  # same user id, different tenant

