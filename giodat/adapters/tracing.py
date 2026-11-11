"""Distributed tracing through OpenTelemetry (DESIGN_LOG 48): obs.span()'s implementation, OTLP to a collector or
Jaeger. Installed by __main__ only when OTEL_EXPORTER_OTLP_ENDPOINT is set; without it obs.span() costs nothing.

One id from end to end: a root span takes the current trace id (obs.trace(): the request's, carried through every
outbox message), so a worker's span joins the trace its message came from, and the trace_id in a log line is the
trace to open in the UI. Postgres, HTTP (Elasticsearch, embeddings, the LLM) and S3 calls become child spans through
the standard instrumentations. Exporting never blocks or fails a request: spans go out in batches, dropped if the
collector is down (the SDK logs it)."""
from __future__ import annotations

import contextlib
import re
from typing import TYPE_CHECKING, Generator, Optional

from .. import obs

if TYPE_CHECKING:
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SpanExporter
    from opentelemetry.sdk.trace.sampling import Sampler
    from opentelemetry.trace import Span

_W3C_TRACE_ID = re.compile(r"^[0-9a-f]{32}$")


def provider(service: str, exporter: SpanExporter, batch: bool = True) -> TracerProvider:
    """A TracerProvider whose root spans carry obs's trace id (tests pass an in-memory exporter, batch=False)."""
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor
    from opentelemetry.sdk.trace.id_generator import RandomIdGenerator

    class IdsFromTrace(RandomIdGenerator):
        def generate_trace_id(self) -> int:
            tid = obs.current_trace_id()
            if tid and _W3C_TRACE_ID.fullmatch(tid) and int(tid, 16):
                return int(tid, 16)
            return super().generate_trace_id()   # a caller's X-Request-Id that isn't one: a trace id of its own

    p = TracerProvider(resource=Resource.create({"service.name": service}), id_generator=IdsFromTrace(),
                       sampler=_only_calls_inside_our_spans())
    p.add_span_processor(BatchSpanProcessor(exporter) if batch else SimpleSpanProcessor(exporter))
    return p


def _only_calls_inside_our_spans() -> Sampler:
    """Keep every trace that starts at a request, message or job; drop a database/HTTP/S3 call that starts one (the
    relay polls every 0.5 s: thousands of one-span traces an hour). Children follow their parent's decision."""
    from opentelemetry.sdk.trace.sampling import ALWAYS_ON, Decision, ParentBased, Sampler, SamplingResult
    from opentelemetry.trace import SpanKind

    class NoLoneCalls(Sampler):
        def should_sample(self, parent_context, trace_id, name, kind=None, attributes=None, links=None,  # noqa: ANN001
                          trace_state=None) -> SamplingResult:  # noqa: ANN001
            if kind == SpanKind.CLIENT:
                return SamplingResult(Decision.DROP)
            return ALWAYS_ON.should_sample(parent_context, trace_id, name, kind, attributes, links, trace_state)

        def get_description(self) -> str:
            return "NoLoneCalls"

    return ParentBased(root=NoLoneCalls())


class _OtelSpan:
    def __init__(self, span: Span) -> None:
        self._span = span

    def set(self, **attrs: object) -> None:
        for key, value in attrs.items():
            if value is not None:
                self._span.set_attribute(key, value if isinstance(value, (str, bool, int, float)) else str(value))

    def rename(self, name: str) -> None:
        self._span.update_name(name)


def span_factory(tracer_provider: TracerProvider) -> obs.SpanFactory:
    from opentelemetry.trace import SpanKind
    tracer = tracer_provider.get_tracer("giodat")
    kinds = {"server": SpanKind.SERVER, "consumer": SpanKind.CONSUMER, "internal": SpanKind.INTERNAL}

    @contextlib.contextmanager
    def start(name: str, kind: str, attrs: dict[str, object]) -> Generator[obs.Span]:
        with tracer.start_as_current_span(name, kind=kinds.get(kind, SpanKind.INTERNAL)) as s:
            wrapped = _OtelSpan(s)
            wrapped.set(**attrs)
            yield wrapped

    return start


def install(service: str, endpoint: str, exporter: Optional[SpanExporter] = None) -> TracerProvider:
    """Trace this process: spans to `endpoint` (OTLP over HTTP), Postgres/HTTP/S3 calls instrumented."""
    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.instrumentation.botocore import BotocoreInstrumentor
    from opentelemetry.instrumentation.psycopg import PsycopgInstrumentor
    from opentelemetry.instrumentation.requests import RequestsInstrumentor

    p = provider(service, exporter or OTLPSpanExporter(endpoint=endpoint.rstrip("/") + "/v1/traces"))
    trace.set_tracer_provider(p)
    PsycopgInstrumentor().instrument(tracer_provider=p)
    RequestsInstrumentor().instrument(tracer_provider=p)
    BotocoreInstrumentor().instrument(tracer_provider=p)
    obs.set_span_factory(span_factory(p))
    return p
