# 11. Delayed retry topics instead of in-process backoff

- Date: 2026-11-01
- Status: Accepted

- **Problem**: workers retried with sleeps (0.5 s → 8 s, about 15 s per message) while holding
  the partition, so one file whose dependency was down stalled every file behind it.
- **Choice**: a couple of sub-second in-process retries for blips, then hand off to shared
  delay tiers (`files.retry.30s|2m|10m`), then the DLQ. Shared tiers (with `source_topic` in the
  envelope) instead of per-stage ones: 3 topics instead of 18, and the retrier never runs handlers.
- **Retrier never sleeps on a head**: every message in a tier has the same delay, so a
  partition's head is always the next one due. If it isn't due yet, pause that partition and seek
  back (`Consumer.hold`), and keep polling the others. This also stays within max.poll.interval.
- **Ordering**: retries may overtake newer messages for the same file. That's acceptable because
  handlers already re-check Postgres state (conditional transitions, version checks).
- **Reconciler interplay**: the retry window must end before `STUCK_AFTER_S`, otherwise a stuck
  file gets a second, parallel chain. Enforced at startup. The DLQ → reconciler requeue path is
  unchanged.
- **Alternatives**: Kafka has no native delayed delivery. A DB-backed delay table would work but
  adds polling load on Postgres. An orchestrator (Temporal) is the bigger version of this, worth
  it only if workflows get much more branching.
