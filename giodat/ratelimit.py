"""Rate-limit policy: per-user and per-tenant buckets for each route group, and the
per-IP guard that runs before token verification. Pure: the buckets themselves are
behind the RateLimiter port (adapters/redis.py, adapters/memory.py)."""
from __future__ import annotations

import ipaddress
import logging
import math
from dataclasses import dataclass
from typing import Iterable, Optional

from . import metrics
from .config import RateLimit
from .ports import Decision, RateLimiter

log = logging.getLogger(__name__)


class RateLimited(Exception):
    code = "rate_limited"

    def __init__(self, decision: Decision):
        super().__init__(f"rate limit exceeded, retry in {decision.retry_after_s:.1f}s")
        self.decision = decision


def enforce(limiter: RateLimiter, route: str, user_id: str, tenant_id: str,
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

    def __init__(self, limiter: RateLimiter, per_ip: RateLimit, auth_fail: RateLimit,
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
