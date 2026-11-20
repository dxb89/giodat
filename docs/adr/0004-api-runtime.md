# 4. API & runtime

- Date: 2026-11-01
- Status: Accepted

- FastAPI with **sync `def` endpoints** (thread pool) — chosen over asyncio: I/O is short and
  bounded, sync libs throughout, workers share services. Tune `API_THREADS` with `DB_POOL_MAX`.
- Timeouts everywhere; dependency timeouts → 503 + Retry-After.
