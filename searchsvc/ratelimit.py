"""Token-bucket rate limiting.

RedisRateLimiter is shared by all API replicas: one atomic Lua script per check,
using Redis server time so replica clock skew doesn't matter. MemoryRateLimiter
implements the same math in-process (tests, single-process dev).
"""
from __future__ import annotations

import ipaddress
import logging
import math
import threading
import time
from dataclasses import dataclass
from typing import Callable, Iterable, Optional

from . import metrics
from .config import RateLimit
from .domain import DomainError

log = logging.getLogger(__name__)


@dataclass
class Decision:
    allowed: bool
    limit: int            # bucket capacity (burst)
    remaining: int        # whole tokens left after this request
    retry_after_s: float  # 0 when allowed


class RateLimited(DomainError):
    code = "rate_limited"
    http_status = 429

    def __init__(self, decision: Decision):
        super().__init__(f"rate limit exceeded, retry in {decision.retry_after_s:.1f}s")
        self.decision = decision


# KEYS[1] = bucket key
# ARGV    = capacity, refill tokens per second, cost
# returns {allowed (0|1), remaining tokens (floor), retry_after_ms}
TOKEN_BUCKET_LUA = """
local capacity = tonumber(ARGV[1])
local rate = tonumber(ARGV[2])
local cost = tonumber(ARGV[3])
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)

local state = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = tonumber(state[1])
local ts = tonumber(state[2])
if tokens == nil or ts == nil then
  tokens = capacity
  ts = now
end

local elapsed = math.max(0, now - ts)
tokens = math.min(capacity, tokens + elapsed * rate / 1000)

local allowed = 0
local retry_ms = 0
if tokens >= cost then
  tokens = tokens - cost
  allowed = 1
else
  retry_ms = math.ceil((cost - tokens) * 1000 / rate)
end

redis.call('HSET', KEYS[1], 'tokens', tostring(tokens), 'ts', tostring(now))
-- idle buckets expire once they would be full again anyway
redis.call('PEXPIRE', KEYS[1], math.ceil(capacity * 1000 / rate) + 1000)
return {allowed, math.floor(tokens), retry_ms}
"""


class RedisRateLimiter:
    def __init__(self, client, fail_open: bool = True, prefix: str = "rl"):
        """`client` needs redis-py's `eval(script, numkeys, *keys_and_args)`."""
        self.client = client
        self.fail_open = fail_open
        self.prefix = prefix

    def ping(self, timeout: float) -> None:
        self.client.ping()  # socket timeouts are 0.25 s

    @classmethod
    def from_url(cls, url: str, fail_open: bool = True) -> "RedisRateLimiter":
        import redis

        # short timeouts: the limiter must never be what makes the API slow
        client = redis.Redis.from_url(url, socket_timeout=0.25, socket_connect_timeout=0.25)
        return cls(client, fail_open=fail_open)

    def check(self, key: str, limit: RateLimit, cost: int = 1) -> Decision:
        try:
            allowed, remaining, retry_ms = self.client.eval(
                TOKEN_BUCKET_LUA, 1, f"{self.prefix}:{key}", limit.burst, limit.refill_per_s, cost)
        except Exception as exc:  # noqa: BLE001 - redis down/slow
            metrics.RATELIMIT_ERRORS.inc()
            if self.fail_open:
                log.warning("rate limiter unavailable, allowing request: %s", exc)
                return Decision(True, limit.burst, -1, 0.0)
            log.error("rate limiter unavailable, rejecting request: %s", exc)
            return Decision(False, limit.burst, 0, 1.0)
        return Decision(bool(int(allowed)), limit.burst, int(remaining), int(retry_ms) / 1000.0)


class MemoryRateLimiter:
    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self.buckets: dict[str, tuple[float, float]] = {}
        self.lock = threading.Lock()

    def ping(self, timeout: float) -> None:
        return None

    def check(self, key: str, limit: RateLimit, cost: int = 1) -> Decision:
        now = self.clock()
        with self.lock:
            tokens, ts = self.buckets.get(key, (float(limit.burst), now))
            tokens = min(limit.burst, tokens + max(0.0, now - ts) * limit.refill_per_s)
            if tokens >= cost:
                tokens -= cost
                self.buckets[key] = (tokens, now)
                return Decision(True, limit.burst, math.floor(tokens), 0.0)
            self.buckets[key] = (tokens, now)
            retry = math.ceil((cost - tokens) * 1000 / limit.refill_per_s) / 1000.0
            return Decision(False, limit.burst, math.floor(tokens), retry)


class NoRateLimiter:
    def ping(self, timeout: float) -> None:
        return None

    def check(self, key: str, limit: RateLimit, cost: int = 1) -> Decision:
        return Decision(True, limit.burst, limit.burst, 0.0)


def build_rate_limiter(backend: str, redis_url: str, fail_open: bool):
    if backend == "redis":
        return RedisRateLimiter.from_url(redis_url, fail_open=fail_open)
    if backend == "memory":
        return MemoryRateLimiter()
    if backend == "off":
        return NoRateLimiter()
    raise ValueError(f"unknown RATE_LIMIT_BACKEND {backend!r}")


def enforce(limiter, route: str, user_id: str, tenant_id: str,
            user_limit: RateLimit, tenant_limit: RateLimit) -> Decision:
    """Check the tenant bucket, then the user bucket. Raises RateLimited.
    Returns the more restrictive decision (for X-RateLimit-* headers)."""
    tenant = limiter.check(f"{route}:t:{tenant_id}", tenant_limit)
    if not tenant.allowed:
        metrics.RATELIMIT_REJECTED.inc(route=route, scope="tenant")
        raise RateLimited(tenant)
    user = limiter.check(f"{route}:u:{tenant_id}:{user_id}", user_limit)
    if not user.allowed:
        metrics.RATELIMIT_REJECTED.inc(route=route, scope="user")
        raise RateLimited(user)
    return user if user.remaining <= tenant.remaining or tenant.remaining < 0 else tenant


def headers_for(decision: Optional[Decision]) -> dict[str, str]:
    if decision is None or decision.remaining < 0:  # fail-open: no meaningful numbers
        return {}
    h = {"X-RateLimit-Limit": str(decision.limit), "X-RateLimit-Remaining": str(max(0, decision.remaining))}
    if not decision.allowed:
        h["Retry-After"] = str(max(1, math.ceil(decision.retry_after_s)))
    return h


# ------------------------------------------------------------------ per-IP, before authentication
Network = ipaddress.IPv4Network | ipaddress.IPv6Network


def _networks(cidrs: Iterable[str]) -> tuple[Network, ...]:
    return tuple(ipaddress.ip_network(c, strict=False) for c in cidrs)


def _in(ip: str, nets: tuple[Network, ...]) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in n for n in nets)


def client_ip(peer: Optional[str], forwarded_for: Optional[str], trusted: tuple[Network, ...]) -> str:
    """The address to limit. X-Forwarded-For is only believed when the direct
    peer is a trusted proxy; then the rightmost address that isn't a trusted
    proxy is the client (anything left of it could be forged by the client)."""
    if not peer:
        return "unknown"
    if not trusted or not _in(peer, trusted):
        return peer
    hops = [h.strip() for h in (forwarded_for or "").split(",") if h.strip()]
    for hop in reversed(hops):
        try:
            ipaddress.ip_address(hop)
        except ValueError:
            return peer  # garbage in the header: don't trust any of it
        if not _in(hop, trusted):
            return hop
    return hops[0] if hops else peer


def ip_bucket(ip: str) -> str:
    """IPv6 clients usually get a whole /64: limit the prefix, not each address."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if addr.version == 6:
        if addr.ipv4_mapped:  # ::ffff:198.51.100.7 is that IPv4 client
            return str(addr.ipv4_mapped)
        return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    return str(addr)


@dataclass
class IpVerdict:
    key: Optional[str]                     # bucket key, None when exempt
    rejected: Optional[Decision] = None
    reason: str = ""


class IpGuard:
    """Limits each client address *before* its token is verified, so a flood of
    bad tokens costs the API almost nothing:

    - every request spends from a generous per-IP bucket;
    - each 401 spends from a small per-IP auth-failure bucket, and once that's
      empty, requests with credentials are refused without checking them.

    Defence in depth: the cheapest place for this is the edge (load balancer /
    WAF / nginx `limit_req`, see deploy/edge-nginx.conf); this covers
    deployments without one and attackers who reach the API directly.
    """

    def __init__(self, limiter, per_ip: RateLimit, auth_fail: RateLimit,
                 trusted_proxies: Iterable[str] = (), exempt: Iterable[str] = ()):
        self.limiter = limiter
        self.per_ip = per_ip
        self.auth_fail = auth_fail
        self.trusted = _networks(trusted_proxies)
        self.exempt = _networks(exempt)

    def before(self, peer: Optional[str], forwarded_for: Optional[str], has_credentials: bool) -> IpVerdict:
        ip = client_ip(peer, forwarded_for, self.trusted)
        if self.exempt and _in(ip, self.exempt):
            return IpVerdict(None)
        key = ip_bucket(ip)
        d = self.limiter.check(f"ip:{key}", self.per_ip)
        if not d.allowed:
            metrics.RATELIMIT_REJECTED.inc(route="any", scope="ip")
            return IpVerdict(key, d, "too many requests from this address")
        if has_credentials:
            # peek (cost 0): blocked once fewer than one failure token is left
            f = self.limiter.check(f"ipfail:{key}", self.auth_fail, cost=0)
            if 0 <= f.remaining < 1:
                retry = math.ceil(1000 / self.auth_fail.refill_per_s) / 1000.0
                metrics.RATELIMIT_REJECTED.inc(route="any", scope="ip_auth_fail")
                return IpVerdict(key, Decision(False, f.limit, 0, retry), "too many failed authentication attempts")
        return IpVerdict(key)

    def after(self, verdict: IpVerdict, status: int) -> None:
        if verdict.key is not None and status == 401:
            self.limiter.check(f"ipfail:{verdict.key}", self.auth_fail)
