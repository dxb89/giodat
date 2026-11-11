import os
import shutil
import socket
import subprocess
import tempfile
import time

import pytest

from giodat.adapters.memory import MemoryRateLimiter
from giodat.adapters.redis import RedisRateLimiter
from giodat.api import headers_for
from giodat.config import RateLimit, RateLimits, _parse_limit
from giodat.ports import Decision
from giodat.ratelimit import RateLimited, enforce

LIMIT = RateLimit(per_minute=60, burst=3)  # 1 token/s, bucket of 3


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


# ------------------------------------------------------------------ token bucket math
def test_burst_then_refill():
    clock = Clock()
    rl = MemoryRateLimiter(clock)
    assert [rl.check("k", LIMIT).allowed for _ in range(4)] == [True, True, True, False]
    denied = rl.check("k", LIMIT)
    assert not denied.allowed and denied.retry_after_s == pytest.approx(1.0)
    clock.t += 1.0
    assert rl.check("k", LIMIT).allowed
    assert not rl.check("k", LIMIT).allowed


def test_refill_caps_at_burst():
    clock = Clock()
    rl = MemoryRateLimiter(clock)
    rl.check("k", LIMIT)
    clock.t += 3600
    assert rl.check("k", LIMIT).remaining == 2  # full bucket (3) minus this request


def test_keys_are_independent():
    rl = MemoryRateLimiter(Clock())
    for _ in range(3):
        rl.check("a", LIMIT)
    assert not rl.check("a", LIMIT).allowed
    assert rl.check("b", LIMIT).allowed


def test_enforce_user_and_tenant_buckets():
    rl = MemoryRateLimiter(Clock())
    user, tenant = RateLimit(60, 2), RateLimit(60, 3)
    enforce(rl, "upload", "alice", "acme", user, tenant)
    enforce(rl, "upload", "alice", "acme", user, tenant)
    with pytest.raises(RateLimited):  # alice's own bucket is empty
        enforce(rl, "upload", "alice", "acme", user, tenant)
    with pytest.raises(RateLimited):  # tenant bucket now empty too (3 tenant checks so far)
        enforce(rl, "upload", "bob", "acme", user, tenant)
    enforce(rl, "upload", "carol", "globex", user, tenant)  # other tenant unaffected


def test_headers():
    assert headers_for(Decision(True, 10, 7, 0)) == {"X-RateLimit-Limit": "10", "X-RateLimit-Remaining": "7"}
    h = headers_for(Decision(False, 10, 0, 2.3))
    assert h["Retry-After"] == "3" and h["X-RateLimit-Remaining"] == "0"
    assert headers_for(Decision(True, 10, -1, 0)) == {}  # fail-open: no numbers


def test_limit_parsing_and_route_lookup(monkeypatch):
    assert _parse_limit("30/10") == RateLimit(30.0, 10)
    assert _parse_limit("5") == RateLimit(5.0, 5)
    monkeypatch.setenv("RATE_SEARCH_USER", "10/2")
    assert RateLimits.from_env().for_route("search")[0] == RateLimit(10.0, 2)


# ------------------------------------------------------------------ failure modes
class BrokenRedis:
    def eval(self, *a):
        raise ConnectionError("redis down")


def test_fail_open_allows():
    d = RedisRateLimiter(BrokenRedis(), fail_open=True).check("k", LIMIT)
    assert d.allowed and d.remaining == -1


def test_fail_closed_rejects():
    assert not RedisRateLimiter(BrokenRedis(), fail_open=False).check("k", LIMIT).allowed


# ------------------------------------------------------------------ real Redis + Lua
class MiniRedis:
    """Just enough RESP2 to call EVAL (avoids needing redis-py in the test env)."""

    def __init__(self, port):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=2)
        self.buf = b""

    def _cmd(self, *parts):
        out = b"*%d\r\n" % len(parts)
        for p in parts:
            p = p if isinstance(p, bytes) else str(p).encode()
            out += b"$%d\r\n%s\r\n" % (len(p), p)
        self.sock.sendall(out)
        return self._read()

    def _line(self):
        while b"\r\n" not in self.buf:
            self.buf += self.sock.recv(4096)
        line, self.buf = self.buf.split(b"\r\n", 1)
        return line

    def _read(self):
        line = self._line()
        kind, rest = line[:1], line[1:]
        if kind == b":":
            return int(rest)
        if kind == b"+":
            return rest.decode()
        if kind == b"-":
            raise RuntimeError(rest.decode())
        if kind == b"$":
            n = int(rest)
            if n < 0:
                return None
            while len(self.buf) < n + 2:
                self.buf += self.sock.recv(4096)
            data, self.buf = self.buf[:n], self.buf[n + 2:]
            return data
        if kind == b"*":
            return [self._read() for _ in range(int(rest))]
        raise RuntimeError(f"bad reply {line!r}")

    def eval(self, script, numkeys, *keys_and_args):
        return self._cmd("EVAL", script, numkeys, *keys_and_args)

    def command(self, *parts):
        return self._cmd(*parts)


@pytest.fixture(scope="module")
def redis_server():
    binary = shutil.which("redis-server")
    if not binary:
        pytest.skip("redis-server not installed")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    tmp = tempfile.mkdtemp()
    proc = subprocess.Popen([binary, "--port", str(port), "--save", "", "--appendonly", "no", "--dir", tmp],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(50):
        try:
            MiniRedis(port).command("PING")
            break
        except OSError:
            time.sleep(0.1)
    yield port
    proc.terminate()
    proc.wait(5)


def test_lua_bucket_on_real_redis(redis_server):
    rl = RedisRateLimiter(MiniRedis(redis_server), fail_open=False)
    key = f"test:{os.urandom(4).hex()}"
    limit = RateLimit(per_minute=60, burst=3)
    results = [rl.check(key, limit) for _ in range(4)]
    assert [r.allowed for r in results] == [True, True, True, False]
    assert [r.remaining for r in results[:3]] == [2, 1, 0]
    assert 0 < results[3].retry_after_s <= 1.0
    time.sleep(1.1)  # server-time refill: 1 token/s
    assert rl.check(key, limit).allowed


def test_lua_sets_ttl_so_idle_buckets_vanish(redis_server):
    client = MiniRedis(redis_server)
    rl = RedisRateLimiter(client)
    rl.check("ttl-test", RateLimit(per_minute=60, burst=5))
    ttl = client.command("PTTL", "rl:ttl-test")
    assert 0 < ttl <= 6000  # time to refill 5 tokens at 1/s + 1s slack


def test_lua_is_atomic_under_concurrency(redis_server):
    import threading

    limit = RateLimit(per_minute=1, burst=20)  # effectively no refill during the test
    allowed = []
    lock = threading.Lock()

    def worker():
        rl = RedisRateLimiter(MiniRedis(redis_server), fail_open=False)
        for _ in range(10):
            ok = rl.check("concurrency", limit).allowed
            with lock:
                allowed.append(ok)
    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(allowed) == 20 and len(allowed) == 80  # exactly the burst, never more


# ------------------------------------------------------------------ the identity broadcast over Redis
class _Stop(BaseException):
    """Ends the listener loop in a test (it retries every Exception)."""


class _PubSub:
    def __init__(self, script):
        self.script, self.channels = script, []

    def subscribe(self, channel):
        self.channels.append(channel)

    def get_message(self, timeout):
        if not self.script:
            raise ConnectionError("connection lost")          # a dead connection: the read times out
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class _Subscriber:
    def __init__(self, *rounds):
        self.rounds = list(rounds)

    def pubsub(self, **kwargs):
        if not self.rounds:
            raise _Stop()
        return _PubSub(self.rounds.pop(0))


def test_identity_broadcast_delivers_changes_and_clears_everything_after_each_reconnect():
    from giodat.adapters.redis import RedisInvalidations
    seen = []
    sub = _Subscriber(
        [{"type": "message", "data": b'{"tenant_id": "acme", "user_id": null}'}, ConnectionError("redis restarted")],
        [None, {"type": "message", "data": b"not json"}, {"type": "message", "data": b'{"user_id": "bob"}'}],
    )
    bus = RedisInvalidations(client=None, subscriber=sub, retry_s=0)
    with pytest.raises(_Stop):
        bus._listen(lambda t, u: seen.append((t, u)))
    # on each (re)subscribe everything is dropped (messages may have been missed); a malformed message drops everything
    assert seen == [(None, None), ("acme", None), (None, None), (None, None), (None, "bob")]


def test_a_failed_identity_broadcast_is_counted_and_never_fails_the_change(caplog):
    from giodat.adapters.redis import RedisInvalidations
    from giodat.metrics import REGISTRY

    class Down:
        def publish(self, *a):
            raise ConnectionError("redis down")

    def failed():
        name = 'giodat_identity_broadcast_failed_total{op="publish"}'
        line = [x for x in REGISTRY.render().splitlines() if x.startswith(name)]
        return float(line[0].split()[-1]) if line else 0.0
    before = failed()
    RedisInvalidations(client=Down(), subscriber=None).publish("acme", None)   # no exception: the TTL still bounds it
    assert failed() == before + 1 and "identity broadcast" in caplog.text
