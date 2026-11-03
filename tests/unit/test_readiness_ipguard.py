"""/readyz logic and the pre-auth per-IP guard (no FastAPI needed)."""
import threading
import time

import pytest

from searchsvc.adapters.memory import MemoryRateLimiter
from searchsvc.config import RateLimit, Settings
from searchsvc.health import Readiness
from searchsvc.ratelimit import IpGuard, _networks, client_ip, ip_bucket


# ------------------------------------------------------------------ readiness
def ok(timeout):
    return None


def down(timeout):
    raise ConnectionError("refused")


def test_ready_only_depends_on_required_checks():
    r = Readiness({"postgres": ok, "elasticsearch": down, "kafka": ok}, required=["postgres"], cache_s=0)
    s = r.status()
    assert s["ready"] is True and s["status"] == "degraded"
    assert s["checks"]["elasticsearch"] == {"ok": False, "required": False, "ms": s["checks"]["elasticsearch"]["ms"]}

    r = Readiness({"postgres": down, "elasticsearch": ok}, required=["postgres"], cache_s=0)
    assert r.status()["ready"] is False and r.status()["status"] == "unready"
    assert Readiness({"postgres": ok}, required=["postgres"]).status()["status"] == "ok"


def test_checks_run_in_parallel_and_hung_ones_time_out():
    release = threading.Event()

    def hung(timeout):
        release.wait(5)

    def slow(timeout):
        time.sleep(0.2)
    r = Readiness({"postgres": slow, "redis": slow, "kafka": hung}, required=["postgres"],
                  timeout_s=0.3, cache_s=0)
    t0 = time.monotonic()
    s = r.status()
    elapsed = time.monotonic() - t0
    release.set()
    assert elapsed < 0.8  # not 0.2 + 0.2 + 5
    assert s["checks"]["postgres"]["ok"] and s["checks"]["redis"]["ok"]
    assert s["checks"]["kafka"]["ok"] is False and s["ready"] is True


def test_results_are_cached_briefly():
    calls = []
    now = [0.0]
    r = Readiness({"postgres": lambda t: calls.append(1)}, required=["postgres"], cache_s=2, clock=lambda: now[0])
    r.status(), r.status()
    assert len(calls) == 1
    now[0] = 2.5
    r.status()
    assert len(calls) == 2


def test_no_error_details_in_the_response():
    r = Readiness({"postgres": lambda t: (_ for _ in ()).throw(RuntimeError("password=hunter2 host=db-7"))},
                  required=["postgres"], cache_s=0)
    assert "hunter2" not in str(r.status()) and "db-7" not in str(r.status())


def test_ready_required_is_validated():
    with pytest.raises(ValueError, match="READY_REQUIRED"):
        Settings(ready_required=("postgres", "mongodb"))


def test_container_wires_the_configured_checks(c):
    assert set(c.readiness.checks) == {"postgres", "elasticsearch", "kafka", "storage"}  # memory limiter: no redis
    c.store.down = True
    assert c.readiness.status()["checks"]["storage"]["ok"] is False


# ------------------------------------------------------------------ client IP
TRUSTED = _networks(["10.0.0.0/8"])


@pytest.mark.parametrize("peer,xff,expected", [
    ("203.0.113.9", None, "203.0.113.9"),                            # direct client
    ("203.0.113.9", "1.1.1.1", "203.0.113.9"),                       # untrusted peer: ignore XFF (spoofable)
    ("10.0.0.5", "198.51.100.7", "198.51.100.7"),                    # via our load balancer
    ("10.0.0.5", "6.6.6.6, 198.51.100.7, 10.0.0.9", "198.51.100.7"),  # client-added hops on the left ignored
    ("10.0.0.5", "10.1.1.1, 10.2.2.2", "10.1.1.1"),                  # all trusted: the leftmost
    ("10.0.0.5", "not-an-ip, 198.51.100.7", "198.51.100.7"),          # rightmost untrusted is valid
    ("10.0.0.5", "198.51.100.7, garbage", "10.0.0.5"),                # garbage where the LB writes: trust nothing
    ("10.0.0.5", None, "10.0.0.5"),
    (None, "1.1.1.1", "unknown"),
])
def test_client_ip(peer, xff, expected):
    assert client_ip(peer, xff, TRUSTED) == expected


def test_ipv6_clients_are_limited_per_64():
    assert ip_bucket("2001:db8:1:2:aaaa::1") == ip_bucket("2001:db8:1:2:bbbb::9") == "2001:db8:1:2::/64"
    assert ip_bucket("::ffff:198.51.100.7") == "198.51.100.7"
    assert ip_bucket("198.51.100.7") == "198.51.100.7"


# ------------------------------------------------------------------ guard
PER_IP, AUTH_FAIL = RateLimit(per_minute=60, burst=5), RateLimit(per_minute=6, burst=3)


def guard(per_ip=PER_IP, fail=AUTH_FAIL, **kw):
    now = [0.0]
    return IpGuard(MemoryRateLimiter(clock=lambda: now[0]), per_ip, fail, **kw), now


def test_requests_per_ip_are_limited():
    g, _ = guard()
    verdicts = [g.before("198.51.100.7", None, has_credentials=True) for _ in range(6)]
    assert [v.rejected is None for v in verdicts] == [True] * 5 + [False]
    assert verdicts[-1].rejected.retry_after_s > 0
    assert g.before("198.51.100.8", None, True).rejected is None  # other addresses unaffected


def test_auth_failures_block_credentialed_requests_until_they_refill():
    g, now = guard()
    for _ in range(3):
        v = g.before("198.51.100.7", None, has_credentials=True)
        assert v.rejected is None
        g.after(v, 401)
    v = g.before("198.51.100.7", None, has_credentials=True)
    assert v.rejected is not None and "authentication" in v.reason
    assert g.before("198.51.100.7", None, has_credentials=False).rejected is None  # e.g. /healthz-like calls
    now[0] += 10  # 6/min refill: one failure token back
    assert g.before("198.51.100.7", None, True).rejected is None


def test_successful_requests_do_not_count_as_failures():
    g, _ = guard(per_ip=RateLimit(per_minute=6000, burst=1000))
    for _ in range(50):
        v = g.before("198.51.100.7", None, True)
        assert v.rejected is None
        g.after(v, 200)


def test_users_behind_a_trusted_web_app_get_their_own_buckets():
    g, _ = guard(trusted_proxies=["10.0.0.0/8"])
    for _ in range(3):  # one user keeps sending an expired token through the web app
        g.after(g.before("10.0.0.20", "198.51.100.7", True), 401)
    assert g.before("10.0.0.20", "198.51.100.7", True).rejected is not None
    assert g.before("10.0.0.20", "203.0.113.50", True).rejected is None  # everyone else is fine


def test_exempt_callers_are_not_limited():
    g, _ = guard(exempt=["10.9.0.0/16"])
    for _ in range(50):
        v = g.before("10.9.1.1", None, True)
        assert v.rejected is None and v.key is None
        g.after(v, 401)


def test_fail_open_limiter_never_blocks():
    from searchsvc.adapters.redis import RedisRateLimiter

    class DeadRedis:
        def eval(self, *a):
            raise ConnectionError("redis down")
    g = IpGuard(RedisRateLimiter(DeadRedis(), fail_open=True), RateLimit(60, 1), RateLimit(6, 1))
    for _ in range(5):
        v = g.before("198.51.100.7", None, True)
        assert v.rejected is None
        g.after(v, 401)


def test_the_ip_guard_has_its_own_threads(monkeypatch, c):
    # on the default pool it waits behind busy request handlers, the moment it should shed load
    import anyio
    from helpers import AsgiClient

    from searchsvc.api import create_app

    limiters = []
    real = anyio.to_thread.run_sync

    async def recording(fn, *args, limiter=None, **kw):
        limiters.append((getattr(fn, "__name__", ""), limiter))
        return await real(fn, *args, limiter=limiter, **kw)

    monkeypatch.setattr(anyio.to_thread, "run_sync", recording)
    AsgiClient(create_app(c)).get("/v1/files")  # no credentials: a 401, so before() and after() both run
    guard = [lim for name, lim in limiters if name in ("before", "after")]
    assert len(guard) == 2 and guard[0] is guard[1] and guard[0] is not None
    assert guard[0].total_tokens == 16
