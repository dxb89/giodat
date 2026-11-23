"""Dependency-free Prometheus metrics (text exposition format 0.0.4).

The API serves them at GET /metrics; every worker process serves them on
METRICS_PORT (default 9100) via a tiny background HTTP server. Swap for
prometheus_client / OpenTelemetry later without touching call sites much:
the API surface (inc / set / observe / labels) is the same shape.
"""
from __future__ import annotations

import bisect
import math
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional, Sequence

DEFAULT_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120)


def _escape(v: str) -> str:
    return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _fmt_labels(names: Sequence[str], values: Sequence[str], extra: str = "") -> str:
    parts = [f'{n}="{_escape(v)}"' for n, v in zip(names, values, strict=True)]
    if extra:
        parts.append(extra)
    return "{" + ",".join(parts) + "}" if parts else ""


def _num(x: float) -> str:
    if x == math.inf:
        return "+Inf"
    return repr(float(x)) if not float(x).is_integer() else str(int(x)) if abs(x) < 1e15 else repr(float(x))


class _Metric:
    kind = ""

    def __init__(self, name: str, help_: str, labelnames: Sequence[str] = ()):
        self.name = name
        self.help = help_
        self.labelnames = tuple(labelnames)
        self._lock = threading.Lock()
        REGISTRY.register(self)

    def _key(self, labels: dict) -> tuple:
        if set(labels) != set(self.labelnames):
            raise ValueError(f"{self.name} expects labels {self.labelnames}, got {sorted(labels)}")
        return tuple(str(labels[n]) for n in self.labelnames)

    def header(self) -> list[str]:
        return [f"# HELP {self.name} {self.help}", f"# TYPE {self.name} {self.kind}"]

    def render(self) -> list[str]:
        raise NotImplementedError


class Counter(_Metric):
    kind = "counter"

    def __init__(self, *a: Any, **kw: Any) -> None:
        super().__init__(*a, **kw)
        self._values: dict[tuple, float] = {}

    def inc(self, amount: float = 1.0, **labels) -> None:
        if amount < 0:
            raise ValueError("counters only go up")
        key = self._key(labels)
        with self._lock:
            self._values[key] = self._values.get(key, 0.0) + amount

    def value(self, **labels) -> float:
        return self._values.get(self._key(labels), 0.0)

    def render(self) -> list[str]:
        with self._lock:
            items = sorted(self._values.items())
        return [f"{self.name}{_fmt_labels(self.labelnames, k)} {_num(v)}" for k, v in items]


class Gauge(Counter):
    kind = "gauge"

    def set(self, value: float, **labels) -> None:
        key = self._key(labels)
        with self._lock:
            self._values[key] = float(value)

    def inc(self, amount: float = 1.0, **labels) -> None:
        key = self._key(labels)
        with self._lock:
            self._values[key] = self._values.get(key, 0.0) + amount


class Histogram(_Metric):
    kind = "histogram"

    def __init__(self, name: str, help_: str, labelnames: Sequence[str] = (),
                 buckets: Sequence[float] = DEFAULT_BUCKETS) -> None:
        super().__init__(name, help_, labelnames)
        self.buckets = tuple(sorted(buckets))
        self._data: dict[tuple, list] = {}  # key -> [bucket counts..., sum, count]

    def observe(self, value: float, **labels) -> None:
        key = self._key(labels)
        idx = bisect.bisect_left(self.buckets, value)
        with self._lock:
            d = self._data.setdefault(key, [0] * len(self.buckets) + [0.0, 0])
            if idx < len(self.buckets):
                d[idx] += 1
            d[-2] += value
            d[-1] += 1

    def count(self, **labels) -> int:
        d = self._data.get(self._key(labels))
        return d[-1] if d else 0

    def render(self) -> list[str]:
        out = []
        with self._lock:
            items = sorted((k, list(v)) for k, v in self._data.items())
        for key, d in items:
            cumulative = 0
            for b, n in zip(self.buckets, d, strict=False):  # d ends with [sum, count]
                cumulative += n
                le = 'le="' + _num(b) + '"'
                out.append(f"{self.name}_bucket{_fmt_labels(self.labelnames, key, le)} {cumulative}")
            inf = 'le="+Inf"'
            out.append(f"{self.name}_bucket{_fmt_labels(self.labelnames, key, inf)} {d[-1]}")
            out.append(f"{self.name}_sum{_fmt_labels(self.labelnames, key)} {_num(d[-2])}")
            out.append(f"{self.name}_count{_fmt_labels(self.labelnames, key)} {d[-1]}")
        return out


class Registry:
    def __init__(self) -> None:
        self._metrics: dict[str, _Metric] = {}

    def register(self, metric: _Metric) -> None:
        if metric.name in self._metrics:
            raise ValueError(f"duplicate metric {metric.name}")
        self._metrics[metric.name] = metric

    def render(self) -> str:
        lines = []
        for m in self._metrics.values():
            body = m.render()
            if body:
                lines += m.header() + body
        return "\n".join(lines) + "\n"


REGISTRY = Registry()
CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

# ------------------------------------------------------------------ the metrics
HTTP_REQUESTS = Counter("giodat_http_requests_total", "HTTP requests", ["method", "route", "status"])
HTTP_LATENCY = Histogram("giodat_http_request_duration_seconds", "HTTP request latency", ["method", "route"])
STAGE_MESSAGES = Counter("giodat_stage_messages_total", "Pipeline messages by outcome", ["stage", "outcome"])
STAGE_LATENCY = Histogram("giodat_stage_duration_seconds", "Pipeline handler latency", ["stage"])
STAGE_RETRIES = Counter("giodat_stage_retries_total",
                        "Transient failures retried, by kind (quick = in-process; else the retry tier)",
                        ["stage", "kind"])
MULTIPART_ABORTED = Counter("giodat_multipart_aborted_total",
                            "Stale multipart uploads aborted by housekeeping (orphans)")
DEPENDENCY_UP = Gauge("giodat_dependency_up", "1 if the last readiness check of a dependency passed",
                      ["dependency"])
RETRY_RELEASED = Counter("giodat_retry_released_total", "Messages the retrier sent back to their stage",
                         ["tier", "outcome"])
RETRY_LATENESS = Histogram("giodat_retry_lateness_seconds",
                           "How long after it was due a retry was sent back (retrier lag)", ["tier"],
                           buckets=(0.5, 1, 2, 5, 10, 30, 60, 120, 300, 600))
OUTBOX_PUBLISHED = Counter("giodat_outbox_published_total", "Outbox rows published", [])
OUTBOX_OLDEST_AGE = Gauge("giodat_outbox_oldest_unsent_seconds", "Age of the oldest unsent outbox row", [])
RECONCILER_ACTIONS = Counter("giodat_reconciler_actions_total", "Reconciler outcomes", ["action"])
STAGE_STALLED = Gauge("giodat_stage_stalled",
                      "1 while files wait at a pipeline stage and none passed it for STUCK_AFTER_S", ["stage"])
STAGE_OUTAGE = Gauge("giodat_stage_outage",
                     "1 while a stage's workers report a dependency down (attempts aren't counted)", ["stage"])
FILE_TRANSITIONS = Counter("giodat_file_transitions_total", "File status changes", ["to"])
RATELIMIT_REJECTED = Counter("giodat_ratelimit_rejected_total", "Requests rejected by the rate limiter",
                             ["route", "scope"])
RATELIMIT_ERRORS = Counter("giodat_ratelimit_backend_errors_total", "Rate limiter backend failures", [])
SEARCH_FILTERED = Counter("giodat_search_results_filtered_total",
                          "Search hits dropped by the Postgres access check (index lag)", [])
SEARCH_VECTOR_SKIPPED = Counter("giodat_search_vector_skipped_total",
                                "Searches answered keyword-only (embedding failed, or the index's model differs)",
                                ["reason"])
INDEX_CHUNKS_UNEMBEDDED = Counter("giodat_index_chunks_unembedded_total",
                                  "Chunks indexed without a vector: the file's embedding budget ran out", [])
UPLOAD_REJECTED = Counter("giodat_upload_rejected_total", "Uploads rejected at completion", ["reason"])
SCAN_REJECTED = Counter("giodat_scan_rejected_total", "Versions the scan stage rejected (malware is alerted on)",
                        ["reason"])
# billing's push to the provider (ADR 53): the oldest wait is alerted on (BillingPushBehind)
BILLING_UNPUSHED_OLDEST = Gauge("giodat_billing_unpushed_oldest_seconds",
                                "Age of the oldest closed billing period of a linked tenant not yet pushed", [])
BILLING_PUSH_FAILED = Counter("giodat_billing_push_failed_total", "Billing pushes the provider didn't take", [])
HOUSEKEEPING_JOB_FAILED = Counter("giodat_housekeeping_job_failed_total",
                                  "Housekeeping jobs that failed (`task`: Prometheus owns the label `job`)", ["task"])
HOUSEKEEPING_COMPLETED = Gauge("giodat_housekeeping_last_completed_timestamp_seconds",
                               "When housekeeping last finished a run with every job done, or started (epoch s)", [])
PERIODIC_LAST_SUCCESS = Gauge("giodat_periodic_last_success_timestamp_seconds",
                              "When a periodic job (relay, reconciler, housekeeping) last ran without raising, or "
                              "started (epoch s; `task`: Prometheus owns the label `job`)", ["task"])
# a deletion or purge message Postgres doesn't back (nothing ended, nothing requested): forged, or a bug. Alerted on
DELETIONS_REFUSED = Counter("giodat_deleter_refused_total", "Deletion/purge messages the deleter refused", ["kind"])


# ------------------------------------------------------------------ worker endpoint
class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        if self.path.split("?")[0] not in ("/metrics", "/healthz"):
            self.send_error(404)
            return
        body = (REGISTRY.render() if self.path.startswith("/metrics") else "ok\n").encode()
        self.send_response(200)
        self.send_header("Content-Type", CONTENT_TYPE)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args) -> None:  # keep scrape noise out of the logs
        pass


def serve(port: int, host: str = "0.0.0.0") -> Optional[ThreadingHTTPServer]:
    """Start /metrics + /healthz on a daemon thread (for worker processes)."""
    if port <= 0:
        return None
    server = ThreadingHTTPServer((host, port), _Handler)
    threading.Thread(target=server.serve_forever, name="metrics", daemon=True).start()
    return server
