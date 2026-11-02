"""Text extraction (PDF, DOCX, text) and a subprocess sandbox around it."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from typing import Callable, Sequence

from ..domain import MIME_DOCX, MIME_MARKDOWN, MIME_PDF, MIME_TEXT, PermanentError
from ..ports import ExtractResult

PACKAGE_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class LocalExtractor:
    """In-process extraction. Only call this inside the sandbox in production."""

    def extract(self, data: bytes, mime: str) -> ExtractResult:
        try:
            if mime == MIME_PDF:
                return self._pdf(data)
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

    def _pdf(self, data: bytes) -> ExtractResult:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise PermanentError("password-protected PDF")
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


class SandboxedExtractor:
    """Runs LocalExtractor in a separate, resource-limited Python process.

    Gives crash isolation, memory/CPU/wall-clock limits and a clean environment.
    It does NOT remove network access; in production run the extract worker in a
    container with no network (and ideally gVisor/Firecracker) as well.
    """

    def __init__(self, timeout_s: int = 60, mem_bytes: int = 1 << 30):
        self.timeout_s = timeout_s
        self.mem_bytes = mem_bytes

    def extract(self, data: bytes, mime: str) -> ExtractResult:
        code = ("import sys; sys.path.insert(0, %r); "
                "from searchsvc.adapters.extract_child import main; main()" % PACKAGE_ROOT)
        try:
            proc = subprocess.run(
                [sys.executable, "-I", "-c", code],
                input=mime.encode() + b"\n" + data,
                capture_output=True, timeout=self.timeout_s, env={"PATH": "/usr/bin:/bin"},
                preexec_fn=_limit_resources(self.mem_bytes, self.timeout_s),
            )
        except subprocess.TimeoutExpired as exc:
            raise PermanentError("extraction timed out") from exc
        try:
            out = json.loads(proc.stdout or b"{}")
        except ValueError:
            out = {}
        if "error" in out:
            raise PermanentError(out["error"])
        if proc.returncode != 0 or "pages" not in out:
            raise PermanentError(f"extractor crashed (exit {proc.returncode}); likely resource limit")
        return ExtractResult(pages=out["pages"], metadata=out.get("metadata", {}))


class TesseractOcr:
    """OCR for scanned PDF pages: pdf2image (poppler) + pytesseract."""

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
