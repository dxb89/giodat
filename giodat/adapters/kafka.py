"""Kafka publisher/consumer (confluent-kafka). JSON values, string keys."""
from __future__ import annotations

import json
import logging
import threading
import time
from typing import TYPE_CHECKING, Any, Callable, Optional, Sequence

from ..config import KAFKA_MAX_POLL_INTERVAL_S
from ..ports import Message

if TYPE_CHECKING:  # for annotations only
    from confluent_kafka import Consumer as KafkaClient
    from confluent_kafka import KafkaError, TopicPartition
    from confluent_kafka import Message as KafkaMessage

log = logging.getLogger(__name__)


class KafkaPublisher:
    def __init__(self, bootstrap: str, security: Optional[dict[str, str]] = None):
        self.conf: dict[str, Any] = {
            **(security or {}),   # this service's login and the brokers' CA (Settings.kafka_client_config)
            "bootstrap.servers": bootstrap,
        }
        self._producer: Any = None
        self._admin: Any = None
        self._lazy = threading.Lock()   # readiness checks run on several API threads at once
        self._errors: list[str] = []

    @property
    def producer(self) -> Any:
        """Made at the first publish: an idempotent producer asks the brokers for a producer id, which needs write
        rights; a process that only pings (the APIs, the reconciler) never makes one."""
        with self._lazy:
            if self._producer is None:
                from confluent_kafka import Producer

                self._producer = Producer({
                    **self.conf,
                    "enable.idempotence": True,  # no duplicates from producer retries
                    "acks": "all",
                    "linger.ms": 5,
                    "message.timeout.ms": 30_000,  # fail delivery instead of retrying forever
                })
        return self._producer

    def _on_delivery(self, err: Optional[KafkaError], msg: KafkaMessage) -> None:
        if err is not None:
            self._errors.append(str(err))

    def publish(self, topic: str, key: str, value: dict) -> None:
        self.producer.produce(topic, key=(key or "").encode(), value=json.dumps(value).encode(),
                              on_delivery=self._on_delivery)
        self.producer.poll(0)

    def ping(self, timeout: float) -> None:
        """Readiness: a broker answers a metadata request (an admin client: no producer, no rights needed)."""
        with self._lazy:
            if self._admin is None:
                from confluent_kafka.admin import AdminClient

                self._admin = AdminClient(self.conf)
        self._admin.list_topics(timeout=timeout)

    def flush(self) -> None:
        if self._producer is None:
            return   # nothing published
        remaining = self._producer.flush(30)
        if remaining or self._errors:
            errors, self._errors = self._errors, []
            raise RuntimeError(f"kafka delivery failed: remaining={remaining} errors={errors[:3]}")


class KafkaConsumer:
    def __init__(self, bootstrap: str, group_id: str, topics: Sequence[str], clock: Callable[[], float] = time.time,
                 security: Optional[dict[str, str]] = None):
        from confluent_kafka import Consumer

        self.consumer = Consumer({
            **(security or {}),
            "bootstrap.servers": bootstrap,
            "group.id": group_id,
            "auto.offset.reset": "earliest",
            "enable.auto.commit": False,  # commit only after the handler finished
            "max.poll.interval.ms": KAFKA_MAX_POLL_INTERVAL_S * 1000,  # OCR fits in it (OCR_BUDGET_S)
        })
        self.clock = clock
        self._held: dict[tuple[str, int], tuple[float, Any]] = {}  # (topic, partition) -> (until, TopicPartition)
        # A rebalance drops pause state; a held partition that comes back starts
        # from its committed offset (before the held message) and is re-checked.
        self.consumer.subscribe(list(topics), on_revoke=self._on_revoke, on_lost=self._on_revoke)

    def _on_revoke(self, _consumer: KafkaClient, partitions: list[TopicPartition]) -> None:
        for p in partitions:
            self._held.pop((p.topic, p.partition), None)

    def hold(self, msg: Message, until: float) -> None:
        """Pause the message's partition and rewind to it; resumed by poll() once
        due. Keeps polling (and group membership) going in the meantime, unlike
        sleeping, which would also exceed max.poll.interval.ms for long delays."""
        from confluent_kafka import TopicPartition

        tp = TopicPartition(msg.raw.topic(), msg.raw.partition(), msg.raw.offset())
        self.consumer.pause([tp])
        self.consumer.seek(tp)
        self._held[(tp.topic, tp.partition)] = (until, tp)

    def _resume_due(self) -> None:
        if not self._held:
            return
        now = self.clock()
        due = [k for k, (until, _) in self._held.items() if until <= now]
        if not due:
            return
        tps = [self._held.pop(k)[1] for k in due]
        try:
            self.consumer.resume(tps)
        except Exception as exc:  # noqa: BLE001 - e.g. partition revoked meanwhile; rebalance re-delivers
            log.warning("resume failed for %s: %s", [(t.topic, t.partition) for t in tps], exc)

    def poll(self, timeout: float) -> Optional[Message]:
        self._resume_due()
        if self._held:  # wake up in time for the next due partition
            timeout = max(0.0, min(timeout, min(u for u, _ in self._held.values()) - self.clock()))
        raw = self.consumer.poll(timeout)
        if raw is None:
            return None
        if raw.error():
            log.warning("kafka error: %s", raw.error())
            return None
        data, key = raw.value() or b"", raw.key()
        try:
            value = json.loads(data)
        except ValueError:
            # not JSON: hand it on as text, so the runner dead-letters it (inspectable) instead of losing it
            log.error("undecodable message at %s[%s]@%s", raw.topic(), raw.partition(), raw.offset())
            value = data.decode("utf-8", "replace")
        return Message(topic=raw.topic() or "", key=key.decode() if key else None, value=value, raw=raw)

    def commit(self, msg: Message) -> None:
        self.consumer.commit(message=msg.raw, asynchronous=False)

    def close(self) -> None:
        self.consumer.close()
