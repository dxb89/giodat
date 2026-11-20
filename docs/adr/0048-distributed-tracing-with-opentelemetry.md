# 48. Distributed tracing with OpenTelemetry

- Date: 2026-11-11
- Status: Accepted

The design review's item 9 (one of its smaller points), done for practice; the user's choice: Jaeger, the Python
services. Trace ids already ran from the request through every outbox message to every worker, in logs only. Now
spans: one per API request (named by route template, like the metrics), per pipeline message, per reconciler or
housekeeping run, with Postgres, HTTP and S3 calls as children (the standard instrumentations). The design keeps the
layers: `obs.span()` is a hook that does nothing until `__main__` installs the OpenTelemetry adapter
(`adapters/tracing.py`), so services still import only `obs`. One id, not two: a root span takes the current trace id
(generated ids are W3C-shaped), so the worker's span joins the trace of the request that wrote its message (as a
second root in that trace: the hop through the outbox carries the trace id, not the parent span), and a log line's
`trace_id` opens its trace. Where a trace starts: a pipeline's trace starts at the finalizer (the storage event that starts it carries no trace
id; the upload request is its own trace: tying them would mean keeping the request's trace id on the version). A
database, HTTP or S3 call with no span of ours around it is not recorded (a sampler rule): on the first run the
relay's polling made 872 one-span traces in ten minutes. Not traced: the relay's ticks (every 0.5 s; empty spans), the extractor (no network), the
web apps (the other option; their server actions start the API's spans today). Jaeger keeps traces in memory, capped at 20,000 (`observability/jaeger.yaml`): a lab,
not retention. On Kubernetes only the ingest port is open in the cluster (a NetworkPolicy); the UI has no login, so it
is reached only through `kubectl port-forward`. FastAPI 0.16x traces requests itself once a global tracer exists: its
span would be the root, before our middleware sets the trace id, so it's switched off (`telemetry={"tracing": False}`;
found on the stack, not by the first tests, which never set the global tracer). A client's `X-Request-Id` picks its
request's trace id: it can pile its own requests into one trace, no one else's data (attributes hold no content).
