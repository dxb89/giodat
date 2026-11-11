"""Distributed tracing (adapters/tracing.py, obs.span): one trace id from the request through every message, spans
named by route template, nothing recorded without a tracer. OpenTelemetry's in-memory exporter stands in for Jaeger."""
import pytest
from helpers import AsgiClient

from giodat import obs
from giodat.adapters.memory import MemoryBus, MemoryConsumer
from giodat.ports import Message
from giodat.worker import PeriodicRunner, StageRunner


@pytest.fixture
def spans():
    """Spans finished while the test runs (the tracer is installed into obs, then removed)."""
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from giodat.adapters import tracing

    class Recorded(InMemorySpanExporter):
        provider: TracerProvider        # for tests that act like an instrumentation

    exporter = Recorded()
    provider = tracing.provider("giodat-test", exporter, batch=False)
    previous = obs.set_span_factory(tracing.span_factory(provider))
    exporter.provider = provider
    yield exporter
    obs.set_span_factory(previous)
    provider.shutdown()


def test_without_a_tracer_spans_cost_nothing_and_record_nothing():
    assert obs.set_span_factory(None) is None          # none installed by default (and none left by other tests)
    with obs.trace("ab" * 16), obs.span("work", kind="consumer", file_id="f1") as s:
        s.set(outcome="ok")
        s.rename("other")                              # no-ops: nothing to fail


def test_a_root_span_carries_the_logs_trace_id_and_children_join_it(spans):
    tid = "0123456789abcdef0123456789abcdef"
    with obs.trace(tid), obs.span("outer", kind="consumer") as outer:
        outer.set(file_id="f1", count=3, missing=None)
        with obs.span("inner"):
            pass
    inner, outer_span = spans.get_finished_spans()
    assert format(outer_span.context.trace_id, "032x") == tid          # the id in the logs is the trace in the UI
    assert inner.context.trace_id == outer_span.context.trace_id and inner.parent.span_id == outer_span.context.span_id
    assert dict(outer_span.attributes) == {"file_id": "f1", "count": 3}  # None left out


def test_a_trace_id_that_isnt_w3c_gets_a_trace_of_its_own(spans):
    with obs.trace("my-request-0001"), obs.span("work"):
        pass
    (s,) = spans.get_finished_spans()
    assert s.context.trace_id != 0 and len(format(s.context.trace_id, "032x")) == 32


def test_an_api_request_is_one_server_span_named_by_its_route_template(spans, settings):
    from dataclasses import replace

    from giodat.api import create_app
    from giodat.bootstrap import Container
    c = Container(replace(settings), memory=True)
    api = AsgiClient(create_app(c), headers={"X-User-Id": "alice", "X-Tenant-Id": "acme"})
    tid = "fedcba9876543210fedcba9876543210"
    r = api.get("/v1/files/no-such-file", headers={"X-Request-Id": tid})
    (s,) = [s for s in spans.get_finished_spans() if s.kind.name == "SERVER"]
    assert s.name == "GET /v1/files/{file_id}"                         # the template, never the id
    assert s.attributes["http.route"] == "/v1/files/{file_id}"
    assert s.attributes["http.response.status_code"] == r.status_code
    assert format(s.context.trace_id, "032x") == tid == r.headers["x-request-id"]


def test_a_pipeline_message_continues_the_trace_that_produced_it(spans):
    tid = "00112233445566778899aabbccddeeff"
    bus = MemoryBus()
    r = StageRunner("scan", MemoryConsumer(bus, ["in"]), lambda value: None, bus, "dlq", retry_tiers=())
    assert r.process(Message("in", "k", {"file_id": "f1", "trace_id": tid})) == "ok"
    (s,) = spans.get_finished_spans()
    assert (s.name, s.kind.name, format(s.context.trace_id, "032x")) == ("scan process", "CONSUMER", tid)
    assert s.attributes["file_id"] == "f1" and s.attributes["outcome"] == "ok"
    assert s.attributes["messaging.destination.name"] == "in"


def test_a_periodic_job_is_a_span_per_run_unless_switched_off(spans):
    PeriodicRunner("housekeeping", lambda: None, interval_s=0, sleep=lambda s: None).run(iterations=2)
    PeriodicRunner("relay", lambda: None, interval_s=0, sleep=lambda s: None, traced=False).run(iterations=2)
    assert [s.name for s in spans.get_finished_spans()] == ["housekeeping", "housekeeping"]


def test_a_database_or_http_call_is_recorded_inside_our_spans_only(spans):
    # the instrumentations make a span per query or request: outside a request, message or job (the relay's polling,
    # every 0.5 s) each would be a one-span trace, thousands an hour
    from opentelemetry.trace import SpanKind
    instrumentation = spans.provider.get_tracer("instrumentation")   # what psycopg's instrumentor uses
    with instrumentation.start_as_current_span("SELECT", kind=SpanKind.CLIENT):
        pass
    with obs.trace("ab" * 16), obs.span("index process", kind="consumer"):
        with instrumentation.start_as_current_span("SELECT", kind=SpanKind.CLIENT):
            pass
    assert sorted(s.name for s in spans.get_finished_spans()) == ["SELECT", "index process"]


def test_with_the_global_tracer_set_as_in_production_a_request_is_still_one_trace_under_its_request_id(spans, settings):
    # FastAPI traces requests itself once a global tracer provider exists (as tracing.install sets one): its span
    # would be the root, started before our middleware sets the trace id, so the trace would get a random id
    from dataclasses import replace

    from opentelemetry import trace as ot

    from giodat.api import create_app
    from giodat.bootstrap import Container
    ot.set_tracer_provider(spans.provider)          # once per process: only this test sets it
    c = Container(replace(settings), memory=True)
    api = AsgiClient(create_app(c), headers={"X-User-Id": "alice", "X-Tenant-Id": "acme"})
    tid = "aaaabbbbccccddddeeeeffff00001111"
    api.get("/v1/files", headers={"X-Request-Id": tid})
    servers = [s for s in spans.get_finished_spans() if s.kind.name == "SERVER"]
    assert [s.name for s in servers] == ["GET /v1/files"]
    assert {format(s.context.trace_id, "032x") for s in spans.get_finished_spans()} == {tid}
