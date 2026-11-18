"""Requests through kind's edge until a stop file says stop (make kind-rollout-check, make kind-upgrade-drill).

Usage: kind-traffic.py STOP_FILE CA_FILE [TOKEN_FILE] (a file: a token in the arguments shows in `ps`).
Without a token: the routed apps (the API's liveness, the web apps' login pages); with one, also a signed-in user's
API reads that reach Postgres and Elasticsearch (the old and the new code during an upgrade). Not /readyz: its 503 is
a pod asking to leave the rotation (a busy dependency), not a failed request, and users never call it.
Only a 200 counts as answered; exits 1 if any request failed or none was answered.
"""
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any

import requests

_resolve = socket.getaddrinfo


def resolve(host: str | bytes | None, port: str | int | None, *a: Any, **kw: Any) -> Any:
    # *.giodat.test is this machine's kind (no /etc/hosts entry needed); SNI keeps the name
    if isinstance(host, str) and host.endswith(".giodat.test"):
        host = "127.0.0.1"
    return _resolve(host, port, *a, **kw)


setattr(socket, "getaddrinfo", resolve)  # noqa: B010 (a module function replaced: not an attribute ty knows to assign)
stop_file, ca = sys.argv[1], sys.argv[2]
token = Path(sys.argv[3]).read_text().strip() if len(sys.argv) > 3 else ""
counts: dict[str, int] = {"ok": 0, "failed": 0}
errors: dict[str, int] = {}
failed_at: list[str] = []  # when (UTC), to match failures with pod starts and stops
lock = threading.Lock()
# (host, path, signed in, pause between requests: the signed-in reads stay under the per-user limits, and everything
# together under the edge's per-address limit, 50/s (overlays/kind/edge-middlewares.yaml): in the lab every client is
# this one address, so the generator must not be what the edge rejects: at most ~30/s here plus ~6/s signed in)
targets = [("api.giodat.test", "/healthz", False, 0.2), ("app.giodat.test", "/login", False, 0.2),
           ("admin.giodat.test", "/login", False, 0.2)]
if token:
    targets += [("api.giodat.test", "/v1/files?limit=20", True, 0.5), ("api.giodat.test", "/v1/me", True, 0.5),
                ("api.giodat.test", "/v1/search?q=report", True, 3.0)]


def worker(host: str, path: str, signed_in: bool, pause: float) -> None:
    s = requests.Session()
    if signed_in:
        s.headers["Authorization"] = f"Bearer {token}"
    while not open(stop_file).read().startswith("stop"):
        where = f"{host}{path.split('?')[0]}"
        try:
            r = s.get(f"https://{host}:8088{path}", verify=ca, timeout=10, allow_redirects=False)
            ok, key = r.status_code == 200, f"{where} {r.status_code}"
        except Exception as e:
            ok, key = False, f"{where} {type(e).__name__}"
        with lock:
            counts["ok" if ok else "failed"] += 1
            if not ok:
                errors[key] = errors.get(key, 0) + 1
                failed_at.append(f"{time.strftime('%H:%M:%S', time.gmtime())} {key}")
        time.sleep(pause)


threads = [threading.Thread(target=worker, args=t) for t in targets for _ in range(2)]
for t in threads:
    t.start()
for t in threads:
    t.join()
print(f"requests: {counts['ok']} answered, {counts['failed']} failed {errors}")
for line in failed_at[:50]:
    print(f"  failed {line}")
sys.exit(1 if counts["failed"] or not counts["ok"] else 0)
