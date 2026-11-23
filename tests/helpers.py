"""Shared test helpers: document builders, an in-memory pipeline driver and a
tiny ASGI client (so API tests need no httpx)."""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
from typing import Optional
from urllib.parse import urlencode

from giodat.bootstrap import Container
from giodat.domain import MIME_DOCX, MIME_PDF, MIME_TEXT, User


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_pdf(pages: list[str]) -> bytes:
    """Minimal valid PDF with one Helvetica text line per page (no deps)."""
    objs: list[bytes] = []
    n = len(pages)
    font_id = 3 + 2 * n
    kids = " ".join(f"{3 + 2 * i} 0 R" for i in range(n))
    objs.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objs.append(f"<< /Type /Pages /Kids [{kids}] /Count {n} >>".encode())
    for i, text in enumerate(pages):
        esc = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream = f"BT /F1 12 Tf 50 750 Td ({esc}) Tj ET".encode()
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                    f"/Contents {4 + 2 * i} 0 R /Resources << /Font << /F1 {font_id} 0 R >> >> >>".encode())
        objs.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, start=1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n" % i + body + b"\nendobj\n")
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1))
    for off in offsets:
        out.write(b"%010d 00000 n \n" % off)
    out.write(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref))
    return out.getvalue()


def make_docx(paragraphs: list[str]) -> bytes:
    import docx

    doc = docx.Document()
    for p in paragraphs:
        doc.add_paragraph(p)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


MIMES = {"pdf": MIME_PDF, "docx": MIME_DOCX, "txt": MIME_TEXT}


def init_body(filename: str, data: bytes, mime: Optional[str] = None) -> dict:
    mime = mime or MIMES[filename.rsplit(".", 1)[-1]]
    return {"filename": filename, "size": len(data), "mime": mime, "sha256": sha(data)}


def upload(c: Container, user: User, filename: str, data: bytes, mime: Optional[str] = None,
           idem: Optional[str] = None, complete: bool = True, verify: bool = True) -> dict:
    """init -> PUT bytes to the presigned URL(s) -> complete (like a real client).

    complete only queues verification; with verify=True we also run the
    finalizer (what the finalizer worker does on the queued request)."""
    resp = c.uploads.init_upload(user, init_body(filename, data, mime), idem)
    up = resp.get("upload")
    if up is None:
        return resp
    if up["type"] == "single" and up["method"] == "POST":
        c.store.upload_post(up, data)
    elif up["type"] == "single":
        c.store.upload_url(up["url"], data)
    else:
        size = up["part_size"]
        for part in up["parts"]:
            n = part["n"]
            c.store.upload_url(part["url"], data[(n - 1) * size:n * size])
    if not complete:
        return resp
    queued = c.uploads.complete(user, resp["file_id"])
    if not verify:
        return queued
    c.finalizer.finalize(resp["file_id"])
    return c.repo.get(resp["file_id"]).public()


def drain(c: Container, max_rounds: int = 20) -> None:
    """Run relay + every stage consumer until the in-memory pipeline is idle."""
    state = vars(c)  # the runners live on the container: their consumer offsets must survive between drains
    if "_test_workers" not in state:
        runners = [c.stage_runner(name, quick_retries=0, sleep=lambda s: None)
                   for name in c.settings.topics.consumers]   # every consumer worker (one table)
        # retries are released immediately here (no waiting in tests)
        tiers = [t.topic for t in c.settings.retry_tiers]
        state["_test_workers"] = runners, c.retrier(c.consumer("g-retrier", tiers, clock=lambda: float("inf")),
                                                    clock=lambda: float("inf"))
    runners, retrier = state["_test_workers"]
    for _ in range(max_rounds):
        moved = c.relay.run_once()
        for r in runners:
            moved += r.run(max_messages=100)
        moved += retrier.run(max_messages=100)
        if not moved:
            return
    raise AssertionError("pipeline did not settle")


# ------------------------------------------------------------------ ASGI client
class AsgiResponse:
    def __init__(self, status: int, headers: list, body: bytes):
        self.status_code = status
        self.headers = {k.decode(): v.decode() for k, v in headers}
        self.body = body

    def json(self):
        return json.loads(self.body)


class AsgiClient:
    def __init__(self, app, headers: Optional[dict] = None):
        self.app = app
        self.default_headers = headers or {}

    def request(self, method: str, path: str, json_body=None, params=None, headers=None) -> AsgiResponse:
        body = b"" if json_body is None else json.dumps(json_body).encode()
        hdrs = {**self.default_headers, **(headers or {})}
        if json_body is not None:
            hdrs["content-type"] = "application/json"
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
            "scheme": "http", "path": path, "raw_path": path.encode(), "root_path": "",
            "query_string": urlencode(params or {}).encode(), "server": ("test", 80), "client": ("127.0.0.1", 1),
            "headers": [(k.lower().encode(), str(v).encode()) for k, v in hdrs.items()],
        }
        sent = {"status": 500, "headers": [], "body": b""}
        received = False

        async def receive():
            nonlocal received
            if not received:
                received = True
                return {"type": "http.request", "body": body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                sent["status"] = message["status"]
                sent["headers"] = message.get("headers", [])
            elif message["type"] == "http.response.body":
                sent["body"] += message.get("body", b"")

        async def run():
            try:
                await self.app(scope, receive, send)
            except Exception:  # Starlette re-raises after sending the 500 response
                pass

        asyncio.run(run())
        return AsgiResponse(sent["status"], sent["headers"], sent["body"])

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def post(self, path, **kw):
        return self.request("POST", path, **kw)

    def delete(self, path, **kw):
        return self.request("DELETE", path, **kw)
