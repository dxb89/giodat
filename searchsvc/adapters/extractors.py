"""Text extraction (PDF, DOCX, text) and a subprocess sandbox around it."""
from __future__ import annotations

import io
import json
import math
import os
import signal
import socket
import socketserver
import subprocess
import sys
import threading
from typing import Any, Callable, Optional, Sequence

from ..domain import MIME_DOCX, MIME_MARKDOWN, MIME_PDF, MIME_TEXT, PermanentError
from ..ports import ExtractResult

PACKAGE_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class LocalExtractor:
    """In-process extraction. Only call this inside the sandbox in production."""

    def ping(self, timeout: float) -> None:
        return None  # in-process: always there

    def extract(self, data: bytes, mime: str, max_pages: Optional[int] = None) -> ExtractResult:
        try:
            if mime == MIME_PDF:
                return self._pdf(data, max_pages)
            if mime == MIME_DOCX:
                return self._docx(data)
            if mime in (MIME_TEXT, MIME_MARKDOWN):
                text = data.decode("utf-8", errors="replace")
                return ExtractResult(pages=text.split("\f"))  # form feed = page break
        except PermanentError:
            raise
        except Exception as exc:  # parser blew up on malformed input
            raise PermanentError(f"corrupt or unsupported document ({type(exc).__name__})") from exc
        raise PermanentError(f"no extractor for {mime}")

    def _pdf(self, data: bytes, max_pages: Optional[int] = None) -> ExtractResult:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise PermanentError("password-protected PDF")
        if max_pages is not None and len(reader.pages) > max_pages:  # counting is cheap; extracting isn't
            return ExtractResult(pages=[], page_count=len(reader.pages))
        pages = [(p.extract_text() or "") for p in reader.pages]
        meta = reader.metadata or {}
        return ExtractResult(pages=pages, metadata={
            "title": str(meta.get("/Title", "") or ""), "author": str(meta.get("/Author", "") or ""),
        })

    def _docx(self, data: bytes) -> ExtractResult:
        import docx

        doc = docx.Document(io.BytesIO(data))
        parts = [p.text for p in doc.paragraphs if p.text.strip()]
        for table in doc.tables:
            for row in table.rows:
                cells = [c.text.strip() for c in row.cells if c.text.strip()]
                if cells:
                    parts.append(" | ".join(cells))
        props = doc.core_properties
        return ExtractResult(pages=["\n".join(parts)],  # DOCX has no fixed pagination
                             metadata={"title": props.title or "", "author": props.author or ""})


def _limit_resources(mem_bytes: int, cpu_s: int) -> Callable[[], None]:
    def apply() -> None:  # runs in the child between fork and exec
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (mem_bytes, mem_bytes))
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_s, cpu_s))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
    return apply


def _run_sandboxed(request: dict, data: bytes, timeout_s: int, mem_bytes: int) -> Any:
    """Run `extract_child` on `data` in a separate, resource-limited Python process.

    Gives crash isolation, memory/CPU/wall-clock limits (inherited by the tools it
    starts: pdftoppm, tesseract) and a clean environment, so a parser exploit lands
    in a process without the worker's credentials. Network isolation comes from
    where this runs: the `extractor` container (no network), see `extractor_server`.
    """
    code = ("import sys; sys.path.insert(0, %r); "
            "from searchsvc.adapters.extract_child import main; main()" % PACKAGE_ROOT)
    proc = subprocess.Popen(
        [sys.executable, "-I", "-c", code],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env={"PATH": "/usr/bin:/bin"}, preexec_fn=_limit_resources(mem_bytes, timeout_s),
        start_new_session=True,  # its own process group: a timeout kills pdftoppm/tesseract too
    )
    try:
        stdout, _ = proc.communicate(json.dumps(request).encode() + b"\n" + data, timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        raise PermanentError(f"{request['op']} timed out") from exc
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass  # the group is already gone
        proc.communicate()  # reap
    try:
        out = json.loads(stdout or b"{}")
    except ValueError:
        out = {}
    if "error" in out:
        raise PermanentError(out["error"])
    if proc.returncode != 0 or "result" not in out:
        raise PermanentError(f"{request['op']} crashed (exit {proc.returncode}); likely resource limit")
    return out["result"]


def _call_extractor(socket_path: str, request: dict, data: bytes, wait_s: float) -> Any:
    """`_run_sandboxed` in the `extractor` container. A down or crashed extractor raises
    OSError/ValueError (retried); only a verdict about the file is a PermanentError."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(wait_s)
        sock.connect(socket_path)
        sock.sendall(json.dumps(request).encode() + b"\n" + data)
        sock.shutdown(socket.SHUT_WR)
        reply = b"".join(iter(lambda: sock.recv(1 << 16), b""))
    out = json.loads(reply)
    if "error" in out:
        raise PermanentError(out["error"])
    if out.get("busy"):
        raise ExtractorBusy("every extractor slot stayed busy; retried later")
    return out["result"]


class ExtractorBusy(Exception):
    """Not a PermanentError: the stage runner retries the message (delayed retry tier)."""


def extractor_server(socket_path: str, max_timeout_s: int, mem_bytes: int,
                     concurrency: int = 1) -> socketserver.ThreadingUnixStreamServer:
    """The `extractor` service: runs sandbox requests from extract workers, which reach
    it over a Unix socket on a shared volume (the container has no network).

    At most `concurrency` sandboxes at once (memory: concurrency x mem_bytes). A request
    that gets no slot within one extraction's time limit is answered "busy" (the worker
    retries it later) instead of waiting unseen until the worker's timeout."""
    slots = threading.BoundedSemaphore(concurrency)

    class Handler(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            header, data = self.rfile.readline(), self.rfile.read()
            if not header.strip():
                return  # a probe (a worker's outage ping): connected and closed, nothing to run
            req = json.loads(header)
            timeout = max(1, min(max_timeout_s, math.ceil(req.pop("timeout_s", max_timeout_s))))
            out: dict
            if not slots.acquire(timeout=max_timeout_s):
                out = {"busy": True}
            else:
                try:
                    out = {"result": _run_sandboxed(req, data, timeout, mem_bytes)}
                except PermanentError as exc:
                    out = {"error": str(exc)}
                finally:
                    slots.release()
            self.wfile.write(json.dumps(out).encode())

    if os.path.exists(socket_path):
        os.unlink(socket_path)  # left over from a previous run
    server = socketserver.ThreadingUnixStreamServer(socket_path, Handler)
    server.daemon_threads = True
    return server


class _Sandbox:
    """Runs requests in the sandbox: in the `extractor` container when `socket_path`
    is set (production, compose), else in a local subprocess (tests, dev)."""

    def __init__(self, timeout_s: int = 60, mem_bytes: int = 1 << 30, socket_path: str = ""):
        self.timeout_s = timeout_s
        self.mem_bytes = mem_bytes
        self.socket_path = socket_path

    def ping(self, timeout: float) -> None:
        """Is the `extractor` service there? Connecting proves it (an empty request is a probe);
        a local subprocess sandbox is always there."""
        if self.socket_path:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(timeout)
                sock.connect(self.socket_path)

    def _run(self, request: dict, data: bytes, timeout_s: int) -> Any:
        if not self.socket_path:
            return _run_sandboxed(request, data, timeout_s, self.mem_bytes)
        # the server enforces timeout_s; waiting for a slot takes at most one more extraction
        # (then "busy"), and the margin covers the transfer and process start
        wait_s = self.timeout_s + timeout_s + 15
        return _call_extractor(self.socket_path, {**request, "timeout_s": timeout_s}, data, wait_s)


class SandboxedExtractor(_Sandbox):
    """LocalExtractor in the sandbox."""

    def extract(self, data: bytes, mime: str, max_pages: Optional[int] = None) -> ExtractResult:
        out = self._run({"op": "extract", "mime": mime, "max_pages": max_pages}, data, self.timeout_s)
        return ExtractResult(pages=out["pages"], metadata=out.get("metadata", {}), page_count=out.get("page_count"))


class SandboxedOcr(_Sandbox):
    """TesseractOcr in the sandbox: poppler and tesseract parse hostile PDFs, so they
    never run in the worker. Raises PermanentError if OCR crashes or times out (the
    extract stage then skips those pages)."""

    def ocr(self, data: bytes, mime: str, pages: Sequence[int], timeout_s: Optional[float] = None) -> dict[int, str]:
        limit = self.timeout_s if timeout_s is None else max(1, min(self.timeout_s, math.ceil(timeout_s)))
        out = self._run({"op": "ocr", "mime": mime, "pages": list(pages)}, data, limit)
        return {int(i): text for i, text in out.items()}


class TesseractOcr:
    """OCR for scanned PDF pages: pdf2image (poppler) + pytesseract. In-process:
    only call this inside the sandbox (`SandboxedOcr`)."""

    def __init__(self, dpi: int = 200, lang: str = "eng"):
        self.dpi = dpi
        self.lang = lang

    def ocr(self, data: bytes, mime: str, pages: Sequence[int]) -> dict[int, str]:
        import pytesseract
        from pdf2image import convert_from_bytes

        out: dict[int, str] = {}
        for i in pages:
            images = convert_from_bytes(data, dpi=self.dpi, first_page=i + 1, last_page=i + 1)
            if images:
                out[i] = pytesseract.image_to_string(images[0], lang=self.lang)
        return out
