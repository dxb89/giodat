"""Requests through kind's edge until a stop file says stop (make kind-rollout-check, make kind-upgrade-drill).

Usage: kind-traffic.py STOP_FILE CA_FILE [TOKEN_FILE [WRITER_TOKEN_FILE PEER_TOKEN_FILE]] (files: a token in the
arguments shows in `ps`).
Without a token: the routed apps (the API's liveness, the web apps' login pages); with one, also a signed-in user's
API reads that reach Postgres and Elasticsearch (the old and the new code during an upgrade). Not /readyz: its 503 is
a pod asking to leave the rotation (a busy dependency), not a failed request, and users never call it.
With a writer and a peer (two more users of the token's tenant): writes too, one cycle every WRITE_EVERY_S: an upload
(through the presigned storage URL, kind-e2e's forward on localhost:8333), then sharing the writer's last indexed
file with the peer and taking it back. Their outbox messages are what the old and new workers consume mid-rollout.
After the stop, every uploaded file must end `indexed` within SETTLE_S.
Only a 2xx counts as answered; exits 1 if any request failed, none was answered, or an upload didn't end indexed.
"""
import hashlib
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
writer_token, peer_token = (Path(f).read_text().strip() for f in sys.argv[4:6]) if len(sys.argv) > 5 else ("", "")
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


WRITE_EVERY_S = 10.0   # a cycle makes at most 6 requests through the edge: under 1/s (the edge's limit, above)
SETTLE_S = 600         # after the stop: every upload indexed by then (a rollout's backlog, the CPU-capped lab)


def counted(where: str, send: Any, url: str, **kw: Any) -> Any:
    """`send(url, **kw)`'s response if it answered 2xx, else None (counted as failed)."""
    try:
        r = send(url, timeout=10, **kw)
        ok, key = 200 <= r.status_code < 300, f"{where} {r.status_code}"
    except Exception as e:
        r, ok, key = None, False, f"{where} {type(e).__name__}"
    with lock:
        counts["ok" if ok else "failed"] += 1
        if not ok:
            errors[key] = errors.get(key, 0) + 1
            failed_at.append(f"{time.strftime('%H:%M:%S', time.gmtime())} {key}")
    return r if ok else None


def writer(writer_token: str, peer_token: str, uploaded: list[str]) -> None:
    api = "https://api.giodat.test:8088"
    s, peer = requests.Session(), requests.Session()
    s.headers["Authorization"], peer.headers["Authorization"] = f"Bearer {writer_token}", f"Bearer {peer_token}"
    me = counted("api/v1/me (peer)", peer.get, f"{api}/v1/me", verify=ca)   # signed in once: shares need that
    peer_user = me.json()["user"] if me is not None else None
    n = 0
    while not open(stop_file).read().startswith("stop"):
        n += 1
        data = f"upgrade drill write {n} at {time.time()}: quarterly report draft\n".encode()
        body = {"filename": f"drill-{n}.txt", "size": len(data), "mime": "text/plain",
                "sha256": hashlib.sha256(data).hexdigest()}
        init = counted("api/v1/uploads", s.post, f"{api}/v1/uploads", json=body, verify=ca)
        if init is not None:
            file_id, up = init.json()["file_id"], init.json()["upload"]   # one small file: one presigned request
            if up["method"] == "POST":
                put = counted("storage", requests.post, up["url"], data=up["fields"],
                              files={"file": ("upload", data, up["fields"]["Content-Type"])})
            else:
                put = counted("storage", requests.put, up["url"], data=data, headers=up["headers"])
            if put is not None and counted("api/v1/uploads/complete", s.post,
                                           f"{api}/v1/uploads/{file_id}/complete", verify=ca) is not None:
                uploaded.append(file_id)
        if peer_user and len(uploaded) > 1:   # an earlier upload, most likely indexed by now
            shares = f"{api}/v1/files/{uploaded[-2]}/shares"
            if counted("api/v1/files/shares", s.post, shares, json={"email": peer_user["email"]}, verify=ca):
                counted("api/v1/files/shares (revoke)", s.delete, f"{shares}/{peer_user['user_id']}", verify=ca)
        time.sleep(WRITE_EVERY_S)


def settled(writer_token: str, uploaded: list[str]) -> list[str]:
    """The uploads not indexed within SETTLE_S, with their status."""
    s = requests.Session()
    s.headers["Authorization"] = f"Bearer {writer_token}"
    left, deadline = dict.fromkeys(uploaded, "?"), time.time() + SETTLE_S
    while left and time.time() < deadline:
        for file_id in list(left):
            try:
                status = s.get(f"https://api.giodat.test:8088/v1/uploads/{file_id}", verify=ca, timeout=10).json()
                left[file_id] = status["status"]
            except Exception as e:   # noqa: BLE001 - asked again until the deadline
                left[file_id] = type(e).__name__
            if left[file_id] == "indexed":
                del left[file_id]
        time.sleep(5)
    return [f"{file_id} {status}" for file_id, status in left.items()]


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


uploaded: list[str] = []
threads = [threading.Thread(target=worker, args=t) for t in targets for _ in range(2)]
if writer_token:
    threads.append(threading.Thread(target=writer, args=(writer_token, peer_token, uploaded)))
for t in threads:
    t.start()
for t in threads:
    t.join()
print(f"requests: {counts['ok']} answered, {counts['failed']} failed {errors}")
for line in failed_at[:50]:
    print(f"  failed {line}")
unsettled = settled(writer_token, uploaded) if writer_token else []
if writer_token:
    print(f"uploads: {len(uploaded)} written, {len(uploaded) - len(unsettled)} indexed")
for line in unsettled:
    print(f"  not indexed within {SETTLE_S} s: {line}")
sys.exit(1 if counts["failed"] or not counts["ok"] or unsettled or (writer_token and not uploaded) else 0)
