"""Readiness checks for /readyz.

Liveness (/healthz) only says the process is up. Readiness says whether this
instance can serve traffic: the load balancer takes it out of rotation when a
*required* dependency fails (by default only Postgres: every request needs it).
Shared dependencies that only break some features (Elasticsearch: search;
Redis: rate limits, fail-open; Kafka: not used on the request path; storage)
are reported as degraded but keep the instance in rotation, because they're
shared by every instance: failing readiness on them would take the whole API
down (uploads and downloads too) instead of only search. READY_REQUIRED
changes the set.

Checks run in parallel with a timeout, and results are cached briefly so
frequent probes from several load balancers don't hammer the dependencies.
"""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from typing import Callable, Iterable, Mapping

from . import metrics

log = logging.getLogger(__name__)

Check = Callable[[float], None]  # raises when the dependency isn't usable


class Readiness:
    def __init__(self, checks: Mapping[str, Check], required: Iterable[str], timeout_s: float = 1.0,
                 cache_s: float = 2.0, clock: Callable[[], float] = time.monotonic):
        self.checks = dict(checks)
        self.required = frozenset(required) & set(self.checks)
        self.timeout_s = timeout_s
        self.cache_s = cache_s
        self.clock = clock
        self._pool = ThreadPoolExecutor(max_workers=max(1, 2 * len(self.checks)), thread_name_prefix="readyz")
        self._lock = threading.Lock()
        self._cached: tuple[float, dict] | None = None

    def status(self) -> dict:
        """{"ready": bool, "status": "ok"|"degraded"|"unready", "checks": {name: {...}}}.
        Deliberately no error text: this endpoint is reachable from outside."""
        with self._lock:  # one refresh at a time; everyone else gets the fresh result
            now = self.clock()
            if self._cached and now - self._cached[0] < self.cache_s:
                return self._cached[1]
            result = self._run()
            self._cached = (self.clock(), result)
            return result

    def _run(self) -> dict:
        started = {name: (time.monotonic(), self._pool.submit(fn, self.timeout_s))
                   for name, fn in self.checks.items()}
        wait([f for _, f in started.values()], timeout=self.timeout_s + 0.25)
        checks = {}
        for name, (t0, fut) in started.items():
            ok = False
            if fut.done():
                exc = fut.exception()
                ok = exc is None
                if exc is not None:
                    log.warning("readiness: %s failed: %r", name, exc)
            else:
                log.warning("readiness: %s timed out after %.1fs", name, self.timeout_s)
            metrics.DEPENDENCY_UP.set(1 if ok else 0, dependency=name)
            checks[name] = {"ok": ok, "required": name in self.required,
                            "ms": round((time.monotonic() - t0) * 1000, 1)}
        ready = all(c["ok"] for n, c in checks.items() if n in self.required)
        degraded = any(not c["ok"] for c in checks.values())
        return {"ready": ready, "status": "unready" if not ready else "degraded" if degraded else "ok",
                "checks": checks}
