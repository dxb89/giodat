"""Generic consume -> handle -> commit loop with delayed retry topics and a dead-letter queue."""
from __future__ import annotations

import logging
import time
import traceback
from contextlib import nullcontext
from typing import Any, Callable, Iterable, Optional, Protocol, Sequence

from . import metrics
from .config import RetryTier
from .domain import PermanentError
from .obs import log_fields, span, trace
from .ports import Consumer, Message, Publisher

log = logging.getLogger(__name__)


def _file_id(value: Any) -> Optional[str]:
    if not isinstance(value, dict):
        return None
    return value.get("file_id") or value.get("finalize")


# Retry bookkeeping travels inside the message value under this key; the
# runner strips it before calling the handler.
RETRY_KEY = "_retry"


class StageWatch(Protocol):
    """What a stage runner reports (mechanism here; `outage.OutageWatch` decides what it means)."""

    def ok(self) -> None: ...

    def failing(self) -> None: ...


class StageRunner:
    """Processes one message at a time per partition, preserving per-file order.

    - success             -> commit
    - PermanentError      -> DLQ immediately (stages mark FAILED themselves for
                             expected bad input; this is the unexpected case)
    - any other exception -> `quick_retries` immediate retries (blips; well under
                             a second), then hand the message to the next delayed
                             retry tier (another topic) and commit. The partition
                             moves on instead of sleeping on one bad message; the
                             retrier sends it back here when it's due. After the
                             last tier -> DLQ (the reconciler is the backstop).
    - every DLQ entry calls `on_dead_letter(value)`: the reconciler counts it as a
      failed attempt (a file that fails every time must end failed, even while the
      stage keeps moving other files).

    Retried messages can overtake newer ones for the same file. That's fine:
    every handler re-reads the file's state and no-ops if it moved on.
    """

    def __init__(self, name: str, consumer: Consumer, handler: Callable[[dict], object],
                 publisher: Publisher, dlq_topic: str, retry_tiers: Sequence[RetryTier] = (),
                 quick_retries: int = 2, quick_backoff_s: float = 0.2,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.time,
                 on_dead_letter: Optional[Callable[[dict], None]] = None,
                 watch: Optional[StageWatch] = None):
        self.name = name
        self.on_dead_letter = on_dead_letter
        self.watch = watch  # told about successes and transient failures (outage detection)
        self.consumer = consumer
        self.handler = handler
        self.publisher = publisher
        self.dlq_topic = dlq_topic
        self.retry_tiers = tuple(retry_tiers)
        self.quick_retries = quick_retries
        self.quick_backoff_s = quick_backoff_s
        self.sleep = sleep
        self.clock = clock
        self.running = True

    def process(self, msg: Message) -> str:
        # continue the trace that produced this message (or start one)
        with trace(msg.value.get("trace_id") if isinstance(msg.value, dict) else None), \
                span(f"{self.name} process", kind="consumer", **{"messaging.destination.name": msg.topic,
                     "file_id": _file_id(msg.value)}) as sp:
            start = time.monotonic()
            outcome = self._process(msg)
            sp.set(outcome=outcome)
            metrics.STAGE_MESSAGES.inc(stage=self.name, outcome=outcome)
            metrics.STAGE_LATENCY.observe(time.monotonic() - start, stage=self.name)
            log.info("%s: %s", self.name, outcome,
                     extra=log_fields(stage=self.name, outcome=outcome, file_id=_file_id(msg.value),
                                      ms=round((time.monotonic() - start) * 1000, 1)))
            return outcome

    def _process(self, msg: Message) -> str:
        if not isinstance(msg.value, dict):
            self._dead_letter(msg, msg.value, PermanentError("message value is not an object"), {}, 0)
            return "dlq"
        value = dict(msg.value)
        meta = value.pop(RETRY_KEY, None)
        meta = meta if isinstance(meta, dict) else {}
        error: BaseException = RuntimeError("unreachable")
        calls = 0
        for quick in range(self.quick_retries + 1):
            calls += 1
            try:
                self.handler(value)
            except PermanentError as exc:
                self._dead_letter(msg, value, exc, meta, calls)
                return "dlq"
            except Exception as exc:  # noqa: BLE001 - classify everything else as transient
                error = exc
                if quick < self.quick_retries:
                    metrics.STAGE_RETRIES.inc(stage=self.name, kind="quick")
                    self.sleep(self.quick_backoff_s * (2 ** quick))
            else:
                if self.watch is not None:
                    try:
                        self.watch.ok()
                    except Exception:  # noqa: BLE001 - the message succeeded; a watch never changes that
                        log.warning("%s: watch.ok failed", self.name, exc_info=True)
                return "ok"
        if self.watch is not None:
            try:
                self.watch.failing()  # is a dependency down? (pings; at most once per failed message)
            except Exception:  # noqa: BLE001 - the retry below must happen whatever the watch does
                log.warning("%s: watch.failing failed", self.name, exc_info=True)
        return self._schedule_retry(msg, value, error, meta, calls)

    def _schedule_retry(self, msg: Message, value: dict, error: BaseException, meta: dict, calls: int) -> str:
        attempt = int(meta.get("attempt", 0)) + 1  # which tier this would be
        if attempt > len(self.retry_tiers):
            self._dead_letter(msg, value, error, meta, calls)
            return "dlq"
        tier = self.retry_tiers[attempt - 1]
        now = self.clock()
        retry_meta = {"attempt": attempt, "calls": int(meta.get("calls", 0)) + calls,
                      "first_failed_at": meta.get("first_failed_at", now), "last_error": repr(error)[:500]}
        self.publisher.publish(tier.topic, msg.key or "", {
            "source_topic": msg.topic, "stage": self.name, "not_before": now + tier.delay_s,
            "value": {**value, RETRY_KEY: retry_meta},
        })
        self.publisher.flush()  # before the offset is committed: never lose the retry
        metrics.STAGE_RETRIES.inc(stage=self.name, kind=tier.label)
        log.warning("%s: failed %d time(s) (%s); retrying via %s in %.0fs", self.name, retry_meta["calls"],
                    error, tier.topic, tier.delay_s,
                    extra=log_fields(stage=self.name, file_id=_file_id(value), retry_tier=tier.label))
        return "retry"

    def _dead_letter(self, msg: Message, value: Any, exc: BaseException, meta: dict, calls: int) -> None:
        attempts = int(meta.get("calls", 0)) + calls
        # the key says what it was about: a file id, or a user id for a purge job
        log.error("%s: sending message %s to DLQ after %d attempts: %s", self.name, msg.key, attempts, exc)
        self.publisher.publish(self.dlq_topic, msg.key or "", {
            "stage": self.name, "source_topic": msg.topic, "value": value,
            "error": repr(exc), "trace": traceback.format_exc(limit=5), "attempts": attempts,
            "retry_tiers_used": int(meta.get("attempt", 0)), "first_failed_at": meta.get("first_failed_at"),
            "failed_at": self.clock(),
        })
        self.publisher.flush()
        if self.on_dead_letter is not None and isinstance(value, dict):
            try:
                self.on_dead_letter(value)
            except Exception:  # noqa: BLE001 - it's in the DLQ already; the reconciler is the backstop
                log.warning("%s: couldn't count the dead letter", self.name, exc_info=True)

    def run(self, poll_timeout: float = 1.0, max_messages: Optional[int] = None) -> int:
        handled = 0
        while self.running:
            msg = self.consumer.poll(poll_timeout)
            if msg is None:
                if max_messages is not None:
                    break
                continue
            self.process(msg)
            self.consumer.commit(msg)
            handled += 1
            if max_messages is not None and handled >= max_messages:
                break
        return handled

    def stop(self, *_: object) -> None:
        self.running = False


class DlqReplay:
    """Sends dead letters back to the stage they failed in (an operator's command, docs/RUNBOOK.md), once the cause
    is fixed: every consumer is idempotent, so replaying is safe. Only to a pipeline stage's topic (a forged entry, or
    the retrier's "invalid envelope" one, goes nowhere: counted as refused). Runs until the queue is drained; an entry
    dead-lettered after the run started (a permanent error coming straight back) waits for the next run, or the replay
    would loop on it. No stage filter: Kafka commits one offset per partition, so skipping entries would lose them."""

    def __init__(self, consumer: Consumer, publisher: Publisher, allowed_topics: Iterable[str],
                 clock: Callable[[], float] = time.time):
        self.consumer = consumer
        self.publisher = publisher
        self.allowed_topics = frozenset(allowed_topics)
        self.clock = clock
        self.started_at = clock()

    def run(self, apply: bool, poll_timeout: float = 5.0) -> dict:
        """apply=False: count what would go back, commit nothing."""
        replayable: dict[str, int] = {}
        replayed = refused = 0
        while (msg := self.consumer.poll(poll_timeout)) is not None:
            env = msg.value if isinstance(msg.value, dict) else {}
            failed_at = env.get("failed_at")
            if isinstance(failed_at, (int, float)) and failed_at >= self.started_at:
                self.consumer.hold(msg, self.clock() + 3600)   # this partition is done for this run
                continue
            source, value, stage = env.get("source_topic"), env.get("value"), env.get("stage")
            if source not in self.allowed_topics or not isinstance(value, dict):
                refused += 1
                log.warning("dlq replay: refused an entry (not a stage's message)",
                            extra=log_fields(stage=str(stage), source_topic=str(source)))
            else:
                replayable[str(stage)] = replayable.get(str(stage), 0) + 1
                if apply:
                    self.publisher.publish(source, msg.key or "", value)
                    self.publisher.flush()   # before the offset is committed
                    replayed += 1
                    log.info("dlq replay: %s -> %s", stage, source, extra=log_fields(file_id=_file_id(value)))
            if apply:
                self.consumer.commit(msg)
        self.consumer.close()
        return {"replayable": replayable, "replayed": replayed, "refused": refused}


class RetryRelay:
    """Consumes the retry tier topics and sends each message back to its stage
    topic once it's due.

    It never sleeps on a message that isn't due: it `hold`s it (pauses that
    partition and rewinds), so other tiers and partitions keep flowing. Every
    message in a tier has the same delay, so the head of a partition is always
    the next one due.
    """

    def __init__(self, consumer: Consumer, publisher: Publisher, allowed_topics: Iterable[str], dlq_topic: str,
                 clock: Callable[[], float] = time.time):
        self.consumer = consumer
        self.publisher = publisher
        self.allowed_topics = frozenset(allowed_topics)
        self.dlq_topic = dlq_topic
        self.clock = clock
        self.running = True

    def process(self, msg: Message) -> str:
        env = msg.value if isinstance(msg.value, dict) else {}
        source, value, due = env.get("source_topic"), env.get("value"), env.get("not_before")
        if source not in self.allowed_topics or not isinstance(value, dict) or not isinstance(due, (int, float)):
            # never route a malformed message anywhere but the DLQ
            log.error("retrier: invalid retry message on %s; sending to DLQ", msg.topic)
            self.publisher.publish(self.dlq_topic, msg.key or "", {
                "stage": "retrier", "source_topic": msg.topic, "value": msg.value,
                "error": "invalid retry envelope", "failed_at": self.clock(),
            })
            self.publisher.flush()
            metrics.RETRY_RELEASED.inc(tier=msg.topic, outcome="invalid")
            return "invalid"
        now = self.clock()
        if due > now:
            self.consumer.hold(msg, due)
            return "held"
        with trace(value.get("trace_id")), span("retrier release", kind="consumer",
                                                 **{"messaging.destination.name": source, "retry_tier": msg.topic}):
            self.publisher.publish(source, msg.key or "", value)
            self.publisher.flush()  # before the offset is committed
            metrics.RETRY_RELEASED.inc(tier=msg.topic, outcome="released")
            metrics.RETRY_LATENESS.observe(max(0.0, now - due), tier=msg.topic)
            log.info("retrier: %s -> %s", msg.topic, source,
                     extra=log_fields(file_id=_file_id(value), retry_tier=msg.topic, late_s=round(now - due, 1)))
        return "released"

    def run(self, poll_timeout: float = 1.0, max_messages: Optional[int] = None) -> int:
        released = 0
        while self.running:
            msg = self.consumer.poll(poll_timeout)
            if msg is None:
                if max_messages is not None:
                    break
                continue
            if self.process(msg) != "held":
                self.consumer.commit(msg)
                released += 1
            if max_messages is not None and released >= max_messages:
                break
        return released

    def stop(self, *_: object) -> None:
        self.running = False


class PeriodicRunner:
    """Runs a job every `interval_s` (outbox relay, reconciler, housekeeping). A run that raises is logged and
    retried next tick; `giodat_periodic_last_success_timestamp_seconds` shows how long ago one last succeeded."""

    def __init__(self, name: str, job: Callable[[], object], interval_s: float,
                 sleep: Callable[[float], None] = time.sleep, traced: bool = True,
                 clock: Callable[[], float] = time.time):
        self.name = name
        self.job = job
        self.interval_s = interval_s
        self.sleep = sleep
        self.clock = clock
        self.traced = traced  # a span per run; off for the relay (every 0.5 s: its work shows in its messages' traces)
        self.running = True

    def run(self, iterations: Optional[int] = None) -> None:
        metrics.PERIODIC_LAST_SUCCESS.set(self.clock(), task=self.name)   # from the start: an alert needs a sample
        n = 0
        while self.running and (iterations is None or n < iterations):
            try:
                with trace(None), span(self.name) if self.traced else nullcontext():
                    result = self.job()
                metrics.PERIODIC_LAST_SUCCESS.set(self.clock(), task=self.name)
                if result:
                    log.info("%s: %s", self.name, result, extra=log_fields(job=self.name, result=result))
            except Exception:  # noqa: BLE001 - keep the loop alive, log and retry next tick
                log.exception("%s failed", self.name)
            n += 1
            self.sleep(self.interval_s)

    def stop(self, *_: object) -> None:
        self.running = False
