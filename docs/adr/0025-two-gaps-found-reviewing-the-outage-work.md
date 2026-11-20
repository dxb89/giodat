# 25. Two gaps found reviewing the outage work

- Date: 2026-11-05
- Status: Accepted

- **A lost storage event past an upload's deadline still verifies.** `Finalizer.finalize` looks in storage
  before the deadline: bytes that arrived are verified like any upload (accepted, or rejected on a size or
  checksum mismatch), deadline or not; only an upload whose bytes never arrived expires. Why: a lost event
  (a Kafka outage) must not turn a finished upload into an expired one, and the deadline exists to free
  *abandoned* uploads. Cost: one storage check per expired upload; during a storage outage, expiry waits.
- **"Progress past a stage" means a status change.** `file_versions.status_changed_at` (migration 010) is set
  only when a status really changes, never by the reconciler's same-status re-sends, which made a stalled
  stage look busy. Not backfilled: an empty value falls back to `updated_at`. Rollout caveat (migration 010's
  comment overstates it, and an applied migration can't be edited): while old and new code both run, old code
  changing the status of a row the new code already stamped leaves a stale value, so progress can be missed
  until the rollout ends: a brief chance of a false `StageStalled`.
