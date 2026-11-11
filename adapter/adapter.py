"""Translate SeaweedFS filer notifications into S3-style ObjectCreated events.

Reads protobuf EventNotification messages from IN_TOPIC (key = full filer path),
and publishes S3-shaped JSON ({"Records": [...]}) to OUT_TOPIC so the production
finalizer consumer needs no dev-specific code.
"""
import json
import os
import signal
import time
from urllib.parse import quote

import filer_pb2  # generated from filer.proto at image build time
from confluent_kafka import Consumer, Producer

BOOTSTRAP = os.environ.get("KAFKA_BOOTSTRAP", "localhost:19092")
IN_TOPIC = os.environ.get("IN_TOPIC", "seaweedfs_filer")
OUT_TOPIC = os.environ.get("OUT_TOPIC", "s3-events")
WATCH_BUCKET = os.environ.get("WATCH_BUCKET", "uploads-untrusted")
BUCKETS_ROOT = "/buckets/"


def kafka_security():
    """The adapter's own Kafka login and the brokers' CA: the same settings, and the same rule, as giodat's
    (Settings.kafka_client_config; a test keeps the two equal)."""
    conf = {"security.protocol": os.environ.get("KAFKA_SECURITY_PROTOCOL", "PLAINTEXT")}
    if conf["security.protocol"].startswith("SASL_"):
        conf |= {"sasl.mechanisms": os.environ.get("KAFKA_SASL_MECHANISM", "SCRAM-SHA-512"),
                 "sasl.username": os.environ["KAFKA_USERNAME"], "sasl.password": os.environ["KAFKA_PASSWORD"]}
    if os.environ.get("KAFKA_CA_CERT"):
        conf["ssl.ca.location"] = os.environ["KAFKA_CA_CERT"]
    return conf

running = True


def stop(*_):
    global running
    running = False


def to_s3_record(path: str, size: int, mtime: int):
    """Map /buckets/<bucket>/<key> to an S3 Records[] entry, or None to ignore."""
    if not path.startswith(BUCKETS_ROOT):
        return None
    bucket, _, key = path[len(BUCKETS_ROOT):].partition("/")
    if bucket != WATCH_BUCKET or not key:
        return None
    if "/.uploads/" in path or key.startswith(".uploads/"):  # multipart staging area
        return None
    return {
        "eventName": "ObjectCreated:Put",
        "eventTime": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(mtime or time.time())),
        "s3": {
            "bucket": {"name": bucket},
            "object": {"key": quote(key), "size": size},  # URL-encoded, like real S3
        },
    }


def forward(producer, path: str, rec: dict) -> None:
    """Publish one record and wait for the broker's ack. Raises if it wasn't
    delivered: main() then exits without committing, and the restarted
    container re-reads the event (compose: restart: unless-stopped)."""
    errors = []
    producer.produce(OUT_TOPIC, key=path.encode(), value=json.dumps({"Records": [rec]}).encode(),
                     on_delivery=lambda err, _msg: errors.append(err) if err else None)
    if producer.flush(5) > 0 or errors:
        raise RuntimeError(f"could not forward {path}: {errors or 'delivery timed out'}")


def main():
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    consumer = Consumer({
        **kafka_security(),
        "bootstrap.servers": BOOTSTRAP,
        "group.id": "s3-event-adapter",
        "auto.offset.reset": "earliest",
        "enable.auto.commit": False,
    })
    producer = Producer({**kafka_security(), "bootstrap.servers": BOOTSTRAP, "enable.idempotence": True})
    consumer.subscribe([IN_TOPIC])

    while running:
        msg = consumer.poll(1.0)
        if msg is None:
            continue
        if msg.error():
            print("kafka error:", msg.error())
            continue

        ev = filer_pb2.EventNotification()
        try:
            ev.ParseFromString(msg.value())
        except Exception as exc:  # malformed: skip, don't block the partition
            print("bad message, skipping:", exc)
            consumer.commit(message=msg)
            continue

        # creation (or overwrite) of a file: new_entry present and not a directory
        if ev.HasField("new_entry") and not ev.new_entry.is_directory:
            key = msg.key()
            path = key.decode() if key else ""
            rec = to_s3_record(path, ev.new_entry.attributes.file_size, ev.new_entry.attributes.mtime)
            if rec:
                forward(producer, path, rec)
                print("forwarded", path)

        consumer.commit(message=msg)

    consumer.close()


if __name__ == "__main__":
    main()
