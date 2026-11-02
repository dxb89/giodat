"""RateLimiter on Redis: shared by all API replicas. One atomic Lua script per check,
using Redis server time so replica clock skew doesn't matter."""
from __future__ import annotations

import logging
from typing import Any

from .. import metrics
from ..config import RateLimit
from ..ports import Decision

log = logging.getLogger(__name__)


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
    def __init__(self, client: Any, fail_open: bool = True, prefix: str = "rl"):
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
