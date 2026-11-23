"""In-memory doubles of the external systems (object storage, Kafka, Elasticsearch, ClamAV, Redis, the billing
provider) for tests. The repository has none: tests use the real Postgres one (ADR 65)."""
from __future__ import annotations

import base64
import copy
import hashlib
import math
import re
import threading
import time
import uuid
from typing import Callable, Iterable, Iterator, Optional, Sequence
from urllib.parse import parse_qs, urlparse

from ..config import RateLimit
from ..ports import (
    Decision,
    FacetBucket,
    Hit,
    Message,
    ObjectInfo,
    ScanResult,
)

EICAR = b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"


# ------------------------------------------------------------------ storage
class MemoryObjectStore:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], tuple[bytes, str]] = {}
        self.checksums: dict[tuple[str, str], str] = {}  # store-verified sha256 (like S3)
        self.uploads: dict[str, dict] = {}
        self.stream_reads = 0
        self.lock = threading.Lock()
        self.modified: dict[tuple[str, str], float] = {}   # when each object was last written (list_objects)

    def _put(self, bucket: str, key: str, value: tuple[bytes, str]) -> None:
        self.objects[(bucket, key)] = value
        self.modified[(bucket, key)] = time.time()

    def list_objects(self, bucket: str) -> Iterator[dict]:
        for (b, k), (data, _) in sorted(list(self.objects.items())):
            if b == bucket:
                yield {"key": k, "size": len(data), "modified": self.modified.get((b, k), 0.0)}

    def ping(self, timeout: float, bucket: str) -> None:
        if getattr(self, "down", False):
            raise ConnectionError("storage is down")

    # presigned URLs are opaque strings; tests "use" them via upload_url()
    def presign_put(self, bucket: str, key: str, content_type: str, expires_s: int,
                    sha256: Optional[str] = None) -> tuple[str, dict]:
        url = f"memory://{bucket}/{key}?op=put&ct={content_type}&ttl={expires_s}"
        headers = {"Content-Type": content_type}
        if sha256:
            url += f"&sha256={sha256}"
            headers["x-amz-checksum-sha256"] = base64.b64encode(bytes.fromhex(sha256)).decode()
        return url, headers

    def presign_post(self, bucket: str, key: str, content_type: str, size: int, expires_s: int,
                     sha256: Optional[str] = None) -> dict:
        fields = {"key": key, "Content-Type": content_type, "x-policy-size": str(size)}
        if sha256:
            fields["x-amz-checksum-sha256"] = base64.b64encode(bytes.fromhex(sha256)).decode()
        return {"url": f"memory-post://{bucket}", "fields": fields}

    def upload_post(self, post: dict, data: bytes, content_type: Optional[str] = None) -> None:
        """Test helper emulating S3's POST-policy enforcement."""
        f = post["fields"]
        if content_type is not None and content_type != f["Content-Type"]:
            raise ValueError("AccessDenied: Content-Type does not match policy")
        if len(data) > int(f["x-policy-size"]):
            raise ValueError("EntityTooLarge")
        if len(data) < int(f["x-policy-size"]):
            raise ValueError("EntityTooSmall")
        bucket = post["url"].split("://", 1)[1]
        if "x-amz-checksum-sha256" in f:
            if base64.b64encode(hashlib.sha256(data).digest()).decode() != f["x-amz-checksum-sha256"]:
                raise ValueError("BadDigest")
            self.checksums[(bucket, f["key"])] = hashlib.sha256(data).hexdigest()
        self._put(bucket, f["key"], (data, f["Content-Type"]))

    def presign_get(self, bucket: str, key: str, expires_s: int, filename: Optional[str] = None,
                    content_type: Optional[str] = None) -> str:
        from urllib.parse import quote

        from .http_headers import content_disposition
        url = f"memory-download://{bucket}/{key}?op=get&ttl={expires_s}"
        if filename:
            url += "&response-content-disposition=" + quote(content_disposition(filename), safe="")
        if content_type:
            url += "&response-content-type=" + quote(content_type, safe="")
        return url

    def create_multipart(self, bucket: str, key: str, content_type: str) -> str:
        upload_id = uuid.uuid4().hex
        self.uploads[upload_id] = {"bucket": bucket, "key": key, "ct": content_type, "parts": {},
                                   "initiated": getattr(self, "clock", time.time)()}
        return upload_id

    def list_multipart_uploads(self, bucket: str) -> Iterator[dict]:
        for upload_id, up in list(self.uploads.items()):
            if up["bucket"] == bucket:
                yield {"key": up["key"], "upload_id": upload_id, "initiated": up["initiated"]}

    def presign_part(self, bucket: str, key: str, upload_id: str, part_no: int, expires_s: int) -> str:
        return f"memory://{bucket}/{key}?op=part&upload_id={upload_id}&n={part_no}"

    def list_parts(self, bucket: str, key: str, upload_id: str) -> list[dict]:
        up = self.uploads.get(upload_id)
        if not up:
            return []
        return [{"n": n, "etag": hashlib.md5(d).hexdigest(), "size": len(d)}
                for n, d in sorted(up["parts"].items())]

    def complete_multipart(self, bucket: str, key: str, upload_id: str, parts: list[dict]) -> None:
        up = self.uploads.pop(upload_id)
        data = b"".join(up["parts"][p["n"]] for p in sorted(parts, key=lambda p: p["n"]))
        self._put(bucket, key, (data, up["ct"]))

    def abort_multipart(self, bucket: str, key: str, upload_id: str) -> None:
        self.uploads.pop(upload_id, None)

    def head(self, bucket: str, key: str) -> Optional[ObjectInfo]:
        obj = self.objects.get((bucket, key))
        if not obj:
            return None
        return ObjectInfo(size=len(obj[0]), etag=hashlib.md5(obj[0]).hexdigest(),
                          sha256=self.checksums.get((bucket, key)))

    def iter_bytes(self, bucket: str, key: str, chunk_size: int = 1 << 20) -> Iterator[bytes]:
        self.stream_reads += 1
        data = self.get_bytes(bucket, key)
        for i in range(0, len(data), chunk_size):
            yield data[i:i + chunk_size]

    def get_bytes(self, bucket: str, key: str) -> bytes:
        try:
            return self.objects[(bucket, key)][0]
        except KeyError:
            raise FileNotFoundError(f"{bucket}/{key}") from None

    def put_bytes(self, bucket: str, key: str, data: bytes, content_type: str) -> None:
        self._put(bucket, key, (bytes(data), content_type))

    def copy(self, src_bucket: str, src_key: str, dst_bucket: str, dst_key: str) -> None:
        self._put(dst_bucket, dst_key, self.objects[(src_bucket, src_key)])
        if (src_bucket, src_key) in self.checksums:
            self.checksums[(dst_bucket, dst_key)] = self.checksums[(src_bucket, src_key)]

    def delete(self, bucket: str, key: str) -> None:
        self.objects.pop((bucket, key), None)
        self.checksums.pop((bucket, key), None)

    # --- test helpers emulating a client using presigned URLs
    def upload_url(self, url: str, data: bytes) -> None:
        u = urlparse(url)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        bucket, key = u.netloc, u.path.lstrip("/")
        if q["op"] == "put":
            if "sha256" in q:  # signed checksum: the store rejects bad bytes at upload time
                if hashlib.sha256(data).hexdigest() != q["sha256"]:
                    raise ValueError("BadDigest: checksum does not match")
                self.checksums[(bucket, key)] = q["sha256"]
            self._put(bucket, key, (data, q.get("ct", "")))
        elif q["op"] == "part":
            self.uploads[q["upload_id"]]["parts"][int(q["n"])] = data
        else:
            raise ValueError("not an upload URL")

    def keys(self, bucket: str) -> list[str]:
        return sorted(k for b, k in self.objects if b == bucket)


class MemoryBus:
    """Publisher + topic log; MemoryConsumer reads from it with offsets."""

    def __init__(self) -> None:
        self.log: dict[str, list[tuple[str, dict]]] = {}
        self.flushes = 0
        self.group_offsets: dict[tuple[str, str], int] = {}   # (group, topic) -> committed: Kafka keeps them per group

    def ping(self, timeout: float) -> None:
        if getattr(self, "down", False):  # tests flip this to simulate an outage
            raise ConnectionError(f"{type(self).__name__} is down")

    def publish(self, topic: str, key: str, value: dict) -> None:
        self.log.setdefault(topic, []).append((key, copy.deepcopy(value)))

    def flush(self) -> None:
        self.flushes += 1

    def messages(self, topic: str) -> list[dict]:
        return [v for _, v in self.log.get(topic, [])]


class MemoryConsumer:
    """One partition per topic. `hold` pauses a topic until a time (like the
    Kafka consumer pausing a partition), using `clock` (epoch seconds)."""

    def __init__(self, bus: MemoryBus, topics: Sequence[str], clock: Callable[[], float] = time.time,
                 group: Optional[str] = None):
        self.bus = bus
        self.topics = list(topics)
        self.group = group   # given: start where the group committed, like Kafka (else from the start)
        self.committed = {t: bus.group_offsets.get((group, t), 0) if group else 0 for t in self.topics}
        self.offsets = dict(self.committed)
        self.held: dict[str, float] = {}
        self.clock = clock

    def poll(self, timeout: float) -> Optional[Message]:
        now = self.clock()
        for t in self.topics:
            if self.held.get(t, 0.0) > now:
                continue
            self.held.pop(t, None)
            log = self.bus.log.get(t, [])
            if self.offsets[t] < len(log):
                key, value = log[self.offsets[t]]
                msg = Message(topic=t, key=key, value=copy.deepcopy(value), raw=self.offsets[t])
                self.offsets[t] += 1
                return msg
        return None

    def commit(self, msg: Message) -> None:
        self.committed[msg.topic] = msg.raw + 1
        if self.group:
            self.bus.group_offsets[(self.group, msg.topic)] = msg.raw + 1

    def hold(self, msg: Message, until: float) -> None:
        self.offsets[msg.topic] = msg.raw  # redeliver this message
        self.held[msg.topic] = until

    def close(self) -> None:
        pass


# ------------------------------------------------------------------ scanning
class FakeScanner:
    """Flags the EICAR test string, like a real antivirus would."""

    def __init__(self) -> None:
        self.calls = 0

    def ping(self, timeout: float) -> None:
        if getattr(self, "down", False):  # tests flip this to simulate an outage
            raise ConnectionError("scanner is down")

    def scan(self, chunks: Iterable[bytes]) -> ScanResult:
        self.calls += 1
        data = b"".join(chunks)
        if EICAR in data:
            return ScanResult(clean=False, signature="Eicar-Test-Signature")
        return ScanResult(clean=True)


class NullOcr:
    def ocr(self, data: bytes, mime: str, pages: Sequence[int], timeout_s: Optional[float] = None) -> dict[int, str]:
        return {}


# ------------------------------------------------------------------ search index
_TOKEN = re.compile(r"\w+", re.UNICODE)


def _visible(src: dict, filters: dict) -> bool:
    if src.get("tenant_id") != filters["tenant_id"]:
        return False
    p = filters["principal"]
    if not (src.get("owner_id") == p or p in src.get("acl", [])):
        return False
    if filters.get("mime") and src.get("mime") not in filters["mime"]:
        return False
    if filters.get("owner_id") and src.get("owner_id") != filters["owner_id"]:
        return False
    if filters.get("not_owner_id") and src.get("owner_id") == filters["not_owner_id"]:
        return False
    if filters.get("created_from") and src.get("created_at", "") < filters["created_from"]:
        return False
    if filters.get("created_to") and src.get("created_at", "") >= filters["created_to"]:
        return False
    return True


class MemorySearchIndex:
    def __init__(self, model: str = "hashing") -> None:
        self.docs: dict[str, dict] = {}
        self.model = model  # what its vectors came from (Elasticsearch: the index's _meta)

    def embedding_model(self) -> str:
        return self.model

    def ping(self, timeout: float) -> None:
        if getattr(self, "down", False):  # tests flip this to simulate an outage
            raise ConnectionError(f"{type(self).__name__} is down")

    def bulk_index(self, docs: Sequence[dict]) -> None:
        for d in docs:
            d = dict(d)
            self.docs[d.pop("_id")] = d

    def set_acl(self, file_id: str, acl: Sequence[str]) -> None:
        for d in self.docs.values():
            if d["file_id"] == file_id:
                d["acl"] = list(acl)

    def delete_file(self, file_id: str, below_version: Optional[int] = None, version: Optional[int] = None) -> None:
        for _id, d in list(self.docs.items()):
            if d["file_id"] != file_id:
                continue
            if version is not None and d["version"] != version:
                continue
            if below_version is not None and d["version"] >= below_version:
                continue
            del self.docs[_id]

    def lexical(self, query: str, filters: dict, size: int) -> list[Hit]:
        terms = [t.lower() for t in _TOKEN.findall(query)]
        scored = []
        for _id, d in self.docs.items():
            if not _visible(d, filters):
                continue
            text = [t.lower() for t in _TOKEN.findall(d["text"])]
            name = [t.lower() for t in _TOKEN.findall(d.get("filename", ""))]
            score = sum(text.count(t) + 2 * name.count(t) for t in terms)
            if score > 0:
                src = {k: v for k, v in d.items() if k != "embedding"}
                scored.append(Hit(_id, float(score), src))
        scored.sort(key=lambda h: (-h.score, h.id))
        return scored[:size]

    def facets(self, query: str, filters: dict, size: int = 10,
               files_per_bucket: int = 200) -> dict[str, list[FacetBucket]]:
        files_by = {"mime": {}, "owner_id": {}}
        for hit in self.lexical(query, filters, size=10_000):
            for field in files_by:
                files_by[field].setdefault(hit.source.get(field), set()).add(hit.source["file_id"])
        return {field: [FacetBucket(v, len(ids), tuple(sorted(ids))[:files_per_bucket])
                        for v, ids in sorted(((v, ids) for v, ids in buckets.items() if v is not None),
                                             key=lambda t: (-len(t[1]), t[0]))[:size]]
                for field, buckets in files_by.items()}

    def knn(self, vector: Sequence[float], filters: dict, k: int) -> list[Hit]:
        def cos(a: Sequence[float], b: Sequence[float]) -> float:
            na = math.sqrt(sum(x * x for x in a)) or 1.0
            nb = math.sqrt(sum(x * x for x in b)) or 1.0
            return sum(x * y for x, y in zip(a, b, strict=True)) / (na * nb)

        scored = [Hit(_id, cos(vector, d["embedding"]), {k2: v for k2, v in d.items() if k2 != "embedding"})
                  for _id, d in self.docs.items() if "embedding" in d and _visible(d, filters)]  # as ES
        scored.sort(key=lambda h: (-h.score, h.id))
        return scored[:k]


# ------------------------------------------------------------------ the identity broadcast
class MemoryInvalidations:
    """The identity broadcast within one process: the API processes of a test share one."""

    def __init__(self) -> None:
        self._handlers: list[Callable[[Optional[str], Optional[str]], None]] = []

    def publish(self, tenant_id: Optional[str], user_id: Optional[str]) -> None:
        for handler in list(self._handlers):
            handler(tenant_id, user_id)

    def subscribe(self, handler: Callable[[Optional[str], Optional[str]], None]) -> None:
        self._handlers.append(handler)


# ------------------------------------------------------------------ rate limiting
# same token-bucket math as adapters/redis.py, in-process (tests, single-process dev)
class MemoryRateLimiter:
    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self.buckets: dict[str, tuple[float, float]] = {}
        self.lock = threading.Lock()

    def ping(self, timeout: float) -> None:
        return None

    def check(self, key: str, limit: RateLimit, cost: int = 1) -> Decision:
        now = self.clock()
        with self.lock:
            tokens, ts = self.buckets.get(key, (float(limit.burst), now))
            tokens = min(limit.burst, tokens + max(0.0, now - ts) * limit.refill_per_s)
            if tokens >= cost:
                tokens -= cost
                self.buckets[key] = (tokens, now)
                return Decision(True, limit.burst, math.floor(tokens), 0.0)
            self.buckets[key] = (tokens, now)
            retry = math.ceil((cost - tokens) * 1000 / limit.refill_per_s) / 1000.0
            return Decision(False, limit.burst, math.floor(tokens), retry)


class NoRateLimiter:
    def ping(self, timeout: float) -> None:
        return None

    def check(self, key: str, limit: RateLimit, cost: int = 1) -> Decision:
        return Decision(True, limit.burst, limit.burst, 0.0)


class MemoryBillingProvider:
    """The billing provider for tests: keeps every report, ignores a repeated idempotency key (as providers do)."""
    def __init__(self) -> None:
        self.reports: list[dict] = []
        self.down = False

    def report(self, customer_id: str, period: str, meter: str, quantity: str, idempotency_key: str) -> None:
        if self.down:
            raise ConnectionError("billing provider is down")
        if any(r["idempotency_key"] == idempotency_key for r in self.reports):
            return
        self.reports.append({"customer_id": customer_id, "period": period, "meter": meter, "quantity": quantity,
                             "idempotency_key": idempotency_key})

