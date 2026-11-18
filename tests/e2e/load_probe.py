"""Behaviour under load, part 2 (`make load-probe`; STATUS "Load test, the concurrency probe"): overloaded search and
ask answer fast with 429 (rate limited) or 503 (busy), with Retry-After, and never time out or fail with a 500.

Against the running stack, as it's configured: a fresh tenant with a few documents, then bursts far past the
per-user limits (README "Rate limits": search 30, ask 5 at once per user) through many parallel connections, then a
check that the stack is fine afterwards. Every answer must be 200 (a degraded one quotes the passages), 429 or 503;
rejections must carry Retry-After and
come fast (they're decided before any work); nothing may take longer than the budget.
Not a test: exit 0 = held, 1 = broken, 2 = inconclusive (a burst reached no user's limit: it overloaded nothing).
"""
from __future__ import annotations

import os
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import requests
import test_stack as e2e

# no answer may take longer: search is bounded by ES_SEARCH_TIMEOUT_S (5 s) plus the work around it; an answer by the
# LLM's own timeout (LLM_TIMEOUT_S: make load-probe reads the running API's value)
BUDGET_S = {"search": 10.0, "ask": float(os.environ.get("LLM_TIMEOUT_S") or "30") + 10.0}   # set but empty: 30
# rejections (429, 503 busy) are decided before the work, so they come faster than the burst's accepted answers
# (both wait alike for an API thread; a fixed line flaked with the machine's load). Without accepted answers to
# compare, this absolute line holds
REJECT_P95_S = 2.0
BURSTS = [  # (endpoint, users, requests, parallel connections)
    # search: 2 users, 32 connections each, past the per-user burst of 30: the limiter must answer the rest at once,
    # however fast the stack is. 5 users (13 each) overloaded compose but not kind: there each search took 8-10 s, so
    # a user's bucket refilled faster than it was spent and the burst only made answers slow (2026-11-18)
    ("search", 2, 400, 64),
    ("ask", 3, 60, 30),
]
DOCS = {
    "probe-harbour.txt": b"The harbour authority publishes tide tables and berth schedules every Monday.",
    "probe-invoice.txt": b"Invoices are paid within thirty days; late invoices carry a two percent fee.",
    "probe-tender.txt": b"The tender closes on the first of March and needs three signed references.",
}


def one(user: e2e.Client, endpoint: str, n: int) -> tuple[str, float, str]:
    """One request: (outcome, seconds, detail). Outcome is the status code or the kind of failure."""
    started = time.monotonic()
    timeout = BUDGET_S[endpoint] + 20   # past the budget, so a slow answer shows as slow, not as a client timeout
    try:
        if endpoint == "search":
            r = requests.get(e2e.API + "/v1/search", headers=user.h, params={"q": f"invoice tender {n}"},
                             timeout=timeout)
        else:
            r = requests.post(e2e.API + "/v1/ask", headers=user.h, json={"question": "When does the tender close?"},
                              timeout=timeout)
    except requests.Timeout:
        return "timeout", time.monotonic() - started, ""
    except requests.RequestException as exc:
        return "connection", time.monotonic() - started, type(exc).__name__
    took = time.monotonic() - started
    if r.status_code in (429, 503) and not r.headers.get("Retry-After"):
        return f"{r.status_code}-no-retry-after", took, r.text[:120]
    detail = r.json().get("message", "") if r.status_code != 200 and r.headers.get("content-type", "").startswith(
        "application/json") else ""
    if endpoint == "ask" and r.status_code == 200 and r.json().get("degraded"):
        # the model was busy or down and ask quoted the passages instead (GLOSSARY "Answer"): an answer, not an error
        return "200-degraded", took, str(r.json()["degraded"])
    return str(r.status_code), took, detail[:80]


def burst(tenant: str, endpoint: str, users: int, total: int, parallel: int) -> list[tuple[str, float, str]]:
    clients = [e2e.Client(tenant=tenant) for _ in range(users)]
    if endpoint == "ask":
        # files are private until shared: without a document of their own, a question finds no sources and is
        # answered at once without the model, so the burst would never reach the model or its answer slots
        for c in clients:   # the document the burst's question is about
            c.wait(c.upload("probe-tender.txt", DOCS["probe-tender.txt"]), timeout=300)
            c.wait_search("tender closes", lambda rs: bool(rs), timeout=60)
    with ThreadPoolExecutor(parallel) as pool:
        return list(pool.map(lambda n: one(clients[n % users], endpoint, n), range(total)))


def p95(xs: list[float]) -> float:
    return statistics.quantiles(xs, n=20)[-1] if len(xs) >= 2 else (xs[0] if xs else 0.0)


def main() -> int:
    if not e2e.API:
        print("E2E_API_URL is not set (make load-probe sets it)")
        return 1
    e2e.wait_ready()
    tenant = e2e.Client().tenant
    owner = e2e.Client(tenant=tenant)
    for name, data in DOCS.items():
        owner.wait(owner.upload(name, data), timeout=300)
    owner.wait_search("tender closes", lambda rs: any(r.get("filename") == "probe-tender.txt" for r in rs), timeout=60)

    problems: list[str] = []
    rejected = 0
    not_overloaded = []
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
        bad = [(o, round(t, 2), d) for o, t, d in results if o not in ("200", "200-degraded", "429", "503")]
        if bad:
            problems.append(f"{endpoint}: {len(bad)} answers outside 200/429/503, e.g. {bad[:3]}")
        slow = [round(t, 2) for _, t, _ in results if t > BUDGET_S[endpoint]]
        if slow:
            problems.append(f"{endpoint}: {len(slow)} answers slower than {BUDGET_S[endpoint]:.0f}s (max {max(slow)}s)")
        # immediate rejections only: a 429, or a 503 "busy" (no answer slot free). A 503 after a timeout
        # (overloaded, or the LLM over its budget) comes after the work and is held to the budget above
        rejections = [t for o, t, d in results if o == "429" or (o == "503" and "busy" in d)]
        line = p95(by["200"]) if by.get("200") else REJECT_P95_S   # real answers only (a quoted one is quick too)
        if rejections and p95(rejections) >= line:
            problems.append(f"{endpoint}: rejections not faster than the work: p95 {p95(rejections):.2f}s >= "
                            f"{line:.2f}s ({'the accepted answers p95' if by.get('200') else 'the fixed line'})")
        # this burst must have overloaded its own users' limits (not only the per-IP guard, not only another burst)
        by_user_limit = sum(1 for o, _, d in results if o == "429" and d.startswith("rate limit exceeded"))
        if not by_user_limit:
            not_overloaded.append(endpoint)
        rejected += len(by.get("429", []))

    time.sleep(15)   # past the bursts' windows: a fresh user must be served again
    ready = requests.get(e2e.API + "/readyz", timeout=10).json().get("status")
    fresh = e2e.Client(tenant=tenant)
    after = fresh.call("GET", "/v1/search", params={"q": "harbour"}).status_code
    # the owner: files are private until shared (a fresh user sees none, and "no answer" would be right for them);
    # the owner took no part in the bursts, so their own limits are untouched
    r = owner.call("POST", "/v1/ask", json={"question": "When are invoices paid?"})
    answered = r.status_code == 200 and bool(r.json().get("answer")) and bool(r.json().get("citations"))
    after_ask = f"{r.status_code}{'' if answered else ' without an answer and a citation'}"
    print(f"afterwards: /readyz {ready}, a fresh user's search -> {after}, the owner's question -> {after_ask}")
    if ready != "ok" or after != 200 or not answered:
        problems.append(f"not recovered: /readyz {ready}, search {after}, ask {after_ask}")

    if problems:
        print("BROKEN:\n  " + "\n  ".join(problems))
        return 1
    if not_overloaded:
        print(f"INCONCLUSIVE: {', '.join(not_overloaded)}: no user's limit was reached (raise BURSTS)")
        return 2
    print(f"HELD: overload answered with {rejected} fast 429s (and 503s where busy), never a timeout or a 500; "
          "recovered afterwards")
    return 0


if __name__ == "__main__":
    sys.exit(main())
