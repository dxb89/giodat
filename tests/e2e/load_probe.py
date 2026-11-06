"""Behaviour under load, part 2 (`make load-probe`; STATUS "Load test, the concurrency probe"): overloaded search and
ask answer fast with 429 (rate limited) or 503 (busy), with Retry-After, and never time out or fail with a 500.

Against the running stack, as it's configured: a fresh tenant with a few documents, then bursts far past the
per-user limits (README "Rate limits": search 30, ask 5 at once per user) through many parallel connections, then a
check that the stack is fine afterwards. Every answer must be 200, 429 or 503; rejections must carry Retry-After and
come fast (they're decided before any work); nothing may take longer than the budget.
Not a test: exit 0 = held, 1 = broken, 2 = inconclusive (no 429 at all: the bursts didn't overload anything).
"""
from __future__ import annotations

import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import requests
import test_stack as e2e

BUDGET_S = 10.0             # no answer may take longer (search and ask have their own time budgets inside it)
REJECT_P95_S = 1.0          # 429s are decided before the work: 95% of them within this
BURSTS = [  # (endpoint, users, requests, parallel connections)
    ("search", 5, 400, 64),
    ("ask", 3, 60, 30),
]
DOCS = {
    "probe-harbour.txt": b"The harbour authority publishes tide tables and berth schedules every Monday.",
    "probe-invoice.txt": b"Invoices are paid within thirty days; late invoices carry a two percent fee.",
    "probe-tender.txt": b"The tender closes on the first of March and needs three signed references.",
}


def wait_ready(timeout_s: int = 900) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            if requests.get(e2e.API + "/readyz", timeout=5).json().get("status") == "ok":
                return
        except (requests.RequestException, ValueError):
            pass
        time.sleep(5)
    raise SystemExit("the stack never became ready")


def one(user: e2e.Client, endpoint: str, n: int) -> tuple[str, float, str]:
    """One request: (outcome, seconds, detail). Outcome is the status code or the kind of failure."""
    started = time.monotonic()
    try:
        if endpoint == "search":
            r = requests.get(e2e.API + "/v1/search", headers=user.h, params={"q": f"invoice tender {n}"}, timeout=30)
        else:
            r = requests.post(e2e.API + "/v1/ask", headers=user.h, json={"question": "When does the tender close?"},
                              timeout=30)
    except requests.Timeout:
        return "timeout", time.monotonic() - started, ""
    except requests.RequestException as exc:
        return "connection", time.monotonic() - started, type(exc).__name__
    took = time.monotonic() - started
    if r.status_code in (429, 503) and not r.headers.get("Retry-After"):
        return f"{r.status_code}-no-retry-after", took, r.text[:120]
    detail = r.json().get("message", "") if r.status_code != 200 and r.headers.get("content-type", "").startswith(
        "application/json") else ""
    return str(r.status_code), took, detail[:80]


def burst(tenant: str, endpoint: str, users: int, total: int, parallel: int) -> list[tuple[str, float, str]]:
    clients = [e2e.Client(tenant=tenant) for _ in range(users)]
    with ThreadPoolExecutor(parallel) as pool:
        return list(pool.map(lambda n: one(clients[n % users], endpoint, n), range(total)))


def p95(xs: list[float]) -> float:
    return statistics.quantiles(xs, n=20)[-1] if len(xs) >= 2 else (xs[0] if xs else 0.0)


def main() -> int:
    if not e2e.API:
        print("E2E_API_URL is not set (make load-probe sets it)")
        return 1
    wait_ready()
    tenant = e2e.Client().tenant
    owner = e2e.Client(tenant=tenant)
    for name, data in DOCS.items():
        owner.wait(owner.upload(name, data), timeout=300)
    owner.wait_search("tender closes", lambda rs: any(r.get("filename") == "probe-tender.txt" for r in rs), timeout=60)

    problems: list[str] = []
    rejected = 0
    for i, (endpoint, users, total, parallel) in enumerate(BURSTS):
        if i:
            time.sleep(15)   # the per-IP bucket refills: each burst meets its own limits, not the last one's
        results = burst(tenant, endpoint, users, total, parallel)
        by = {o: [t for oo, t, _ in results if oo == o] for o in {o for o, _, _ in results}}
        line = ", ".join(f"{o}: {len(ts)} (p95 {p95(ts):.2f}s, max {max(ts):.2f}s)" for o, ts in sorted(by.items()))
        print(f"{endpoint}: {total} requests from {users} users over {parallel} connections -> {line}")
        reasons = {}
        for o, _, d in results:
            if o != "200":
                reason = d.split(", retry in")[0]   # "rate limit exceeded, retry in 5.9s" -> the reason only
                reasons[(o, reason)] = reasons.get((o, reason), 0) + 1
        if reasons:
            print("  rejected: " + "; ".join(f"{o} {r!r} x{n}" for (o, r), n in sorted(reasons.items())))
        bad = [(o, round(t, 2), d) for o, t, d in results if o not in ("200", "429", "503")]
        if bad:
            problems.append(f"{endpoint}: {len(bad)} answers outside 200/429/503, e.g. {bad[:3]}")
        slow = [round(t, 2) for _, t, _ in results if t > BUDGET_S]
        if slow:
            problems.append(f"{endpoint}: {len(slow)} answers slower than {BUDGET_S:.0f}s (max {max(slow)}s)")
        if by.get("429") and p95(by["429"]) > REJECT_P95_S:
            problems.append(f"{endpoint}: rejections not fast: 429 p95 {p95(by['429']):.2f}s > {REJECT_P95_S}s")
        rejected += len(by.get("429", []))

    time.sleep(15)   # past the bursts' windows: a fresh user must be served again
    ready = requests.get(e2e.API + "/readyz", timeout=10).json().get("status")
    after = e2e.Client(tenant=tenant).call("GET", "/v1/search", params={"q": "harbour"}).status_code
    print(f"afterwards: /readyz {ready}, a fresh user's search -> {after}")
    if ready != "ok" or after != 200:
        problems.append(f"not recovered: /readyz {ready}, search {after}")

    if problems:
        print("BROKEN:\n  " + "\n  ".join(problems))
        return 1
    if not rejected:
        print("INCONCLUSIVE: no 429 at all: the bursts didn't overload anything (raise BURSTS)")
        return 2
    print(f"HELD: overload answered with {rejected} fast 429s (and 503s where busy), never a timeout or a 500; "
          "recovered afterwards")
    return 0


if __name__ == "__main__":
    sys.exit(main())
