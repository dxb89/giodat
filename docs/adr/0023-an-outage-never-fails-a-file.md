# 23. An outage never fails a file

- Date: 2026-11-05
- Status: Accepted; the flag's freshness changed by 24

- **Why:** the reconciler can't tell a stage whose dependency is down from lost messages (20): with
  nothing moving past a stage for `STUCK_AFTER_S` it counts an attempt per waiting file, and dead
  letters count too, so an outage of about an hour failed every file waiting behind it and removed
  its bytes. The runbook's answer was to stop the reconciler by hand.
- **Decision (with the user):** files wait out an outage, however long, and resume on their own.
  The stage's own workers tell an outage apart: on a transient failure, a worker pings its
  dependencies (scan: storage, ClamAV; extract: storage, the extractor; index: storage,
  Elasticsearch) and, while one doesn't answer, keeps a flag in `stage_outages` (one row per stage,
  the earliest start kept, refreshed on every failed ping, cleared by the worker that set it on its
  next success). The reconciler checks Kafka itself. Neither the reconciler nor the dead-letter
  counter counts attempts for a stage with a fresh flag, or while Kafka is down. A file that fails
  every time while its dependencies answer still ends failed (invariant 2).
- **Why the workers, not the reconciler:** they hold the dependencies' connections and credentials
  already; the reconciler would need every stage's keys and the extractor's socket (invariant 7b).
  A guess without pings ("several files failed, none succeeded") can't tell two files that fail
  every time from an outage.
- **A stale flag expires** after 5 minutes without a refresh: if a stage's workers are all gone,
  nobody refreshes it, and counting resumes (a dead worker is the reconciler's main case).
- **Visible:** an alert when a stage stops moving while files wait in it; files waiting longer
  than `STUCK_AFTER_S` show "taking longer than usual: it will continue on its own".
- **Cost, accepted:** during an outage, waiting files hold quota and show as processing for as long
  as it lasts.
