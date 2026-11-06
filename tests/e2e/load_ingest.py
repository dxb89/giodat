"""Behaviour under load, not capacity (`make load-ingest`; STATUS "Load tests"): a backlog longer than
STUCK_AFTER_S x MAX_STAGE_ATTEMPTS never fails a file.

Uploads LOAD_FILES unique text files (~5 chunks each) at once into a fresh tenant; the CPU-bound embedder falls
behind and files wait in the pipeline far past STUCK_AFTER_S, so the reconciler must tell a backlog from a lost
message (invariant 2: "an outage never fails a file", `progressed_past`). Then checks the final state:
  - every file ends indexed (none failed, rejected or expired by the wait)
  - no duplicate files, and the tenant's used bytes equal the bytes uploaded (quota)
  - files showed `delayed` while they waited
  - a sample of files is searchable
Runs against the stack started with docker-compose.load.yml (scaled-down thresholds; read from there).
Held needs proof the backlog branch ran: the reconciler's `backlog` count (from Prometheus) above zero.
Not a test: exit 0 = held, 1 = broken, 2 = inconclusive (no backlog past the threshold, or no Prometheus).
"""
from __future__ import annotations

import os
import random
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests
import test_stack as e2e
import yaml

FILES = int(os.environ.get("LOAD_FILES", "600"))
USERS = int(os.environ.get("LOAD_USERS", "40"))       # one tenant; uploads are limited per user (README "Rate limits")
UPLOADERS = int(os.environ.get("LOAD_UPLOADERS", "16"))
DEADLINE_S = int(os.environ.get("LOAD_DEADLINE_S", "3600"))
PROMETHEUS = os.environ.get("PROMETHEUS_URL", "http://localhost:9090")   # compose's; scrapes the reconciler
WORDS = ("archive budget contract delivery engine forecast guideline harbour invoice journal kernel ledger "
         "mandate network outline payroll quarter revenue schedule tender update vendor warehouse yield").split()


def threshold_s() -> int:
    """STUCK_AFTER_S x MAX_STAGE_ATTEMPTS from the override the stack runs with (one owner for the numbers)."""
    load = yaml.safe_load((Path(__file__).resolve().parents[2] / "docker-compose.load.yml").read_text())["x-load"]
    return int(load["STUCK_AFTER_S"]) * int(load["MAX_STAGE_ATTEMPTS"])


class PoliteClient(e2e.Client):
    """A client that does what the web app's upload queue does with a 429: wait Retry-After, try again.
    Its token lasts the whole run (the stack tests' last 10 minutes: a long backlog outlasts them)."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.h = {"Authorization": f"Bearer {e2e.make_token(self.user, self.tenant, ttl=4 * 3600)}"}

    def get_json(self, path, **kw) -> dict:
        r = self.call("GET", path, **kw)
        if r.status_code != 200:
            raise SystemExit(f"GET {path}: {r.status_code} {r.text[:300]}")
        return r.json()

    def call(self, method, path, **kw):
        for _ in range(60):
            r = super().call(method, path, **kw)
            if r.status_code != 429:
                return r
            time.sleep(float(r.headers.get("Retry-After") or 2))
        return r


def wait_ready(timeout_s: int = 900) -> None:
    """The stack was just restarted with the load settings: wait until the API and every dependency answer."""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            if requests.get(e2e.API + "/readyz", timeout=5).json().get("status") == "ok":
                return
        except (requests.RequestException, ValueError):
            pass
        time.sleep(5)
    raise SystemExit("the stack never became ready")


def reconciler_actions(since: float) -> dict[str, int] | None:
    """What the reconciler did during the run (giodat_reconciler_actions_total), from Prometheus: the proof that
    waiting files were classed as a backlog, not lost. None if Prometheus can't say."""
    time.sleep(20)   # one more scrape (every 15 s) so the last round is in
    query = f"sum by (action) (increase(giodat_reconciler_actions_total[{int(time.time() - since)}s]))"   # since then
    try:
        answer = requests.get(f"{PROMETHEUS}/api/v1/query", params={"query": query}, timeout=10).json()
        result = answer["data"]["result"]
    except (requests.RequestException, ValueError, KeyError):
        return None
    return {r["metric"].get("action", "?"): round(float(r["value"][1])) for r in result}


def document(n: int, marker: str) -> bytes:
    rnd = random.Random(n)
    body = " ".join(rnd.choice(WORDS) for _ in range(1300))   # ~5 chunks of 300 words
    return f"load file {n} {marker}\n{body}\n".encode()


def main() -> int:
    if not e2e.API:
        print("E2E_API_URL is not set (make load-ingest sets it)")
        return 1
    limit = threshold_s()
    wait_ready()
    tenant = f"tload{uuid.uuid4().hex[:10]}"
    users = [PoliteClient(tenant=tenant) for _ in range(USERS)]
    marker = f"ldmark{uuid.uuid4().hex[:10]}"   # one searchable word shared by this run's files
    docs = {f"load-{n:04d}.txt": document(n, marker) for n in range(FILES)}
    sent_bytes = sum(len(d) for d in docs.values())

    started = time.time()
    owner = {name: users[i % USERS] for i, name in enumerate(docs)}
    with ThreadPoolExecutor(UPLOADERS) as pool:
        ids = dict(zip(docs, pool.map(lambda name: owner[name].upload(name, docs[name]), docs), strict=True))
    uploaded = time.time()
    print(f"uploaded {FILES} files ({sent_bytes / 1e6:.1f} MB) in {uploaded - started:.0f}s; "
          f"threshold STUCK_AFTER_S x MAX_STAGE_ATTEMPTS = {limit}s")

    status: dict[str, str] = {}
    delayed: set[str] = set()
    last_change = uploaded
    while len([s for s in status.values() if s in e2e.TERMINAL]) < FILES and time.time() - uploaded < DEADLINE_S:
        name_of = {fid: name for name, fid in ids.items()}
        for user in users:   # one batch call per user: batch status shows each caller its own files
            mine = [ids[n] for n in docs if owner[n] is user and status.get(n) not in e2e.TERMINAL]
            if not mine:
                continue
            for body in user.get_json("/v1/uploads", params={"ids": ",".join(mine)})["files"]:
                name = name_of[body["file_id"]]
                if body.get("delayed"):
                    delayed.add(name)
                if body["status"] != status.get(name):
                    status[name], last_change = body["status"], time.time()
        done = sum(1 for s in status.values() if s in e2e.TERMINAL)
        print(f"  {time.time() - uploaded:5.0f}s: {done}/{FILES} ended, {len(delayed)} seen delayed", flush=True)
        time.sleep(10)
    drained_s = last_change - uploaded

    problems = []
    ended = {s: [n for n in status if status[n] == s] for s in set(status.values())}
    if set(ended) != {"indexed"} or len(status) != FILES:
        problems.append(f"not every file ended indexed: { {s: len(v) for s, v in ended.items()} }"
                        f" (of {FILES}; examples {[(n, s) for n, s in status.items() if s != 'indexed'][:5]})")
    listed = []
    for user in users:
        cursor = None
        while True:
            params = {"limit": 100, **({"cursor": cursor} if cursor else {})}
            page = user.get_json("/v1/files", params=params)
            listed += page["files"]
            cursor = page.get("next_cursor")
            if not cursor:
                break
    if len(listed) != FILES or len({f["filename"] for f in listed}) != FILES:
        problems.append(f"files listed: {len(listed)} ({len({f['filename'] for f in listed})} names), expected {FILES}")
    used = users[0].get_json("/v1/me")["tenant"]["used_bytes"]   # the tenant's, across its users
    if used != sent_bytes:
        problems.append(f"quota: used_bytes {used}, uploaded {sent_bytes}")
    if drained_s > limit and not delayed:
        problems.append("files waited past the threshold but none showed `delayed`")
    sample = random.Random(0).sample(sorted(docs), 5)
    for name in sample:
        n = int(name[5:9])
        exact = f"load file {n} {marker}"
        try:
            owner[name].wait_search(exact, lambda rs, name=name: any(r.get("filename") == name for r in rs), timeout=30)
        except AssertionError:
            problems.append(f"{name} not found by search")

    # all tenants' counts (the metric has no tenant): information, not a verdict; this run's files decide "broken"
    actions = reconciler_actions(since=started)
    print(f"drained {drained_s:.0f}s after the uploads (threshold {limit}s); "
          f"{len(delayed)} files seen delayed; used_bytes {used} of {sent_bytes} uploaded; reconciler: {actions}")
    if problems:
        print("BROKEN:\n  " + "\n  ".join(problems))
        return 1
    if drained_s <= limit:
        print(f"INCONCLUSIVE: the backlog drained in {drained_s:.0f}s, within {limit}s: raise LOAD_FILES")
        return 2
    if not actions:   # no answer, or no reconciler series at all (not scraped, or it counted nothing)
        print(f"INCONCLUSIVE: Prometheus ({PROMETHEUS}) shows no reconciler actions: is it scraping worker-reconciler?")
        return 2
    if not actions.get("backlog"):
        print("INCONCLUSIVE: no file sat in one status past STUCK_AFTER_S (the reconciler counted no backlog): "
              "raise LOAD_FILES")
        return 2
    print(f"HELD: a {drained_s:.0f}s backlog (over {limit}s; the reconciler classed waiting files as backlog "
          f"{actions['backlog']} times) ended with every file of this run indexed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
