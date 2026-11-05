"""ClamAV scanner speaking clamd's INSTREAM protocol over TCP (stdlib only)."""
from __future__ import annotations

import socket
import struct
from typing import Iterable

from ..ports import ScanResult

_MAX_PIECE = 64 * 1024


class ClamdScanner:
    def __init__(self, host: str, port: int = 3310, timeout: float = 120.0):
        self.host = host
        self.port = port
        self.timeout = timeout

    def ping(self, timeout: float) -> None:
        """Is clamd up? (its PING command; raises when it doesn't answer PONG)"""
        with socket.create_connection((self.host, self.port), timeout=timeout) as sock:
            sock.sendall(b"zPING\0")
            reply = sock.recv(64)
        if reply.rstrip(b"\0").strip() != b"PONG":
            raise ConnectionError(f"clamd answered {reply[:20]!r} to PING")

    def scan(self, chunks: Iterable[bytes]) -> ScanResult:
        with socket.create_connection((self.host, self.port), timeout=self.timeout) as sock:
            sock.sendall(b"zINSTREAM\0")
            for chunk in chunks:
                for i in range(0, len(chunk), _MAX_PIECE):
                    piece = chunk[i:i + _MAX_PIECE]
                    sock.sendall(struct.pack("!L", len(piece)) + piece)
            sock.sendall(struct.pack("!L", 0))
            reply = b""
            while not reply.endswith(b"\0"):
                data = sock.recv(4096)
                if not data:
                    break
                reply += data
        return parse_reply(reply.rstrip(b"\0").decode(errors="replace"))


def parse_reply(reply: str) -> ScanResult:
    """'stream: OK' | 'stream: <Signature> FOUND' | '<msg> ERROR'."""
    reply = reply.strip()
    if reply.endswith("ERROR") and "size limit exceeded" in reply:
        # the same answer on every retry: a verdict about this file, not an outage
        # (MAX_FILE_BYTES is above clamd's StreamMaxLength: raise both together)
        return ScanResult(clean=False, too_large=True)
    if reply.endswith("ERROR"):
        raise RuntimeError(f"clamd error: {reply}")  # anything else: retried, then DLQ
    if reply.endswith("FOUND"):
        signature = reply.split(":", 1)[-1].strip()[: -len("FOUND")].strip()
        return ScanResult(clean=False, signature=signature)
    if reply.endswith("OK"):
        return ScanResult(clean=True)
    raise RuntimeError(f"unexpected clamd reply: {reply!r}")
