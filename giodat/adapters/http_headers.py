"""HTTP header values the storage adapters put into signed download URLs."""
from __future__ import annotations

from urllib.parse import quote


def content_disposition(filename: str) -> str:
    """`attachment` with an ASCII fallback plus RFC 5987 UTF-8 filename.

    `attachment` makes browsers download instead of render, so an uploaded
    HTML/SVG/text file can never execute in a page context.
    """
    ascii_name = "".join(ch if 32 <= ord(ch) < 127 and ch not in '"\\;' else "_" for ch in filename) or "download"
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename, safe='')}"
