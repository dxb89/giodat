"""RateLimiter on Redis: shared by all API replicas. One atomic Lua script per check,
using Redis server time so replica clock skew doesn't matter."""
from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any, Callable, Optional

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


BROADCAST_FAILED = metrics.Counter("giodat_identity_broadcast_failed_total",
                                   "identity invalidations not broadcast or not received (the cache TTL applies)",
                                   ["op"])


class RedisInvalidations:
    """The identity broadcast over Redis pub/sub: every API process drops a changed identity from its cache at once.
    Degrades to the cache's TTL: a failed publish is counted and logged, never fails the change; a subscriber that
    lost its connection reconnects and drops its whole cache (it may have missed messages)."""

    CHANNEL = "giodat:identity-invalidate"

    def __init__(self, client: Any, subscriber: Any, retry_s: float = 1.0):
        self.client = client            # publishes: short timeouts, never what slows an admin request
        self.subscriber = subscriber    # listens: blocking reads, its own connection
        self.retry_s = retry_s

    @classmethod
    def from_url(cls, url: str) -> "RedisInvalidations":
        import redis

        # the subscriber pings when idle (health_check_interval) and gives up on a silent socket after socket_timeout,
        # so a dead connection raises and reconnects instead of blocking the thread for good
        return cls(redis.Redis.from_url(url, socket_timeout=0.25, socket_connect_timeout=0.25),
                   redis.Redis.from_url(url, socket_connect_timeout=2, socket_timeout=20, health_check_interval=10))

    def publish(self, tenant_id: Optional[str], user_id: Optional[str]) -> None:
        try:
            self.client.publish(self.CHANNEL, json.dumps({"tenant_id": tenant_id, "user_id": user_id}))
        except Exception as exc:
            BROADCAST_FAILED.inc(op="publish")
            log.warning("identity broadcast failed (other processes apply it within the cache TTL): %s", exc)

    def subscribe(self, handler: Callable[[Optional[str], Optional[str]], None]) -> None:
        threading.Thread(target=self._listen, args=(handler,), name="identity-invalidations", daemon=True).start()

    def _listen(self, handler: Callable[[Optional[str], Optional[str]], None]) -> None:
        while True:   # a background thread, not a message handler: waiting before a reconnect is fine here
            try:
                pubsub = self.subscriber.pubsub(ignore_subscribe_messages=True)
                pubsub.subscribe(self.CHANNEL)
                handler(None, None)   # (re)connected: whatever changed meanwhile is dropped with everything
                while True:
                    message = pubsub.get_message(timeout=5)   # None when quiet: the loop pings and goes on
                    if message and message.get("type") == "message":
                        handler(*_who(message.get("data")))
            except Exception as exc:
                BROADCAST_FAILED.inc(op="subscribe")
                log.warning("identity broadcast: subscriber reconnecting: %s", exc)
                time.sleep(self.retry_s)


def _who(data: Any) -> tuple[Optional[str], Optional[str]]:
    """A message's (tenant_id, user_id); anything unreadable means everyone (dropping too much only costs reads)."""
    try:
        body = json.loads(data)
        tenant_id, user_id = body.get("tenant_id"), body.get("user_id")
    except (ValueError, TypeError, AttributeError):
        return None, None
    if not all(v is None or isinstance(v, str) for v in (tenant_id, user_id)):
        return None, None
    return tenant_id, user_id
