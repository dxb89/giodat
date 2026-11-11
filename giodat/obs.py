"""Structured logging + trace ids that follow a file through the pipeline.

A trace id starts at the HTTP request (X-Request-Id, or generated), is stamped
into every outbox payload written while handling it, travels through Kafka in
the message, and is restored by the worker that consumes it, whose own outbox
writes carry it on. One id ties together every log line from upload to indexed.
"""
from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import re
import sys
import time
import uuid
from contextlib import AbstractContextManager
from typing import Callable, Generator, Optional, Protocol

_trace: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("trace_id", default=None)
_VALID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


def new_trace_id() -> str:
    return uuid.uuid4().hex


def current_trace_id() -> Optional[str]:
    return _trace.get()


def clean_trace_id(value: Optional[str]) -> str:
    """Accept a caller-supplied id only if it's safe to log and propagate."""
    return value if value and _VALID.fullmatch(value) else new_trace_id()


@contextlib.contextmanager
def trace(trace_id: Optional[str] = None) -> Generator[str]:
    tid = clean_trace_id(trace_id)
    token = _trace.set(tid)
    try:
        yield tid
    finally:
        _trace.reset(token)


class Span(Protocol):
    """What code may do to the current span: add attributes (never secrets), rename it once its route is known."""
    def set(self, **attrs: object) -> None: ...
    def rename(self, name: str) -> None: ...


class _NoSpan:
    def set(self, **attrs: object) -> None:
        return None

    def rename(self, name: str) -> None:
        return None


SpanFactory = Callable[[str, str, dict[str, object]], AbstractContextManager[Span]]
_spans: Optional[SpanFactory] = None


def set_span_factory(factory: Optional[SpanFactory]) -> Optional[SpanFactory]:
    """Install the tracer (adapters/tracing.py, from __main__ when OTEL_EXPORTER_OTLP_ENDPOINT is set); returns the
    previous one. Without one, spans cost nothing: this module stays dependency-free."""
    global _spans
    previous, _spans = _spans, factory
    return previous


@contextlib.contextmanager
def span(name: str, kind: str = "internal", **attrs: object) -> Generator[Span]:
    """A unit of work in the current trace (kind: server, consumer, internal). Its trace id is the current trace id
    when that's a W3C one (32 hex): the id in the logs is the id to look up in the tracing UI."""
    if _spans is None:
        yield _NoSpan()
        return
    with _spans(name, kind, attrs) as s:
        yield s


def stamp(payload: dict) -> dict:
    """Copy of an outbox payload carrying the current trace id."""
    tid = _trace.get()
    if tid and "trace_id" not in payload:
        return {**payload, "trace_id": tid}
    return payload


class JsonFormatter(logging.Formatter):
    """One JSON object per line: ready for Loki / CloudWatch / ELK."""

    def format(self, record: logging.LogRecord) -> str:
        out = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + f".{int(record.msecs):03d}Z",
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": record.getMessage(),
        }
        tid = _trace.get()
        if tid:
            out["trace_id"] = tid
        for key, value in getattr(record, "fields", {}).items():
            out[key] = value
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(out, default=str)


def setup_logging(level: str = "INFO", json_logs: bool = True) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter() if json_logs else logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)


def log_fields(**fields) -> dict:
    """logger.info("msg", extra=log_fields(file_id=..., stage=...))"""
    return {"fields": fields}
