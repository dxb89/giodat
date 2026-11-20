# 37. Purging a user is a job for the deleter

- Date: 2026-11-11
- Status: Accepted

Design review item 7 (c); the user chose the reply and the worker. The purge ran inside the request, so a user with
thousands of files could time it out. Now the request queues a purge job (an outbox message on the deleter's topic,
a kind of its own, as `s3-events` carries finalize requests besides storage events), deactivates the user at once
and answers `202` `{user_id, status: "purging"}`; the counts move to the audit log (`admin.user_purge_done`, written
when the job finishes), where admins already look. The job runs in the deleter worker (no new deployment or
credentials): up to 200 files per message, then the received shares, the rest re-queued, so no message runs past
its time budget. The job is queued before the deactivation, and also deactivates: a request that dies in between
still ends purged. Idempotent in its effects (ended files and revoked shares aren't listed again); the counts are best effort: a
step that crashes between ending files and re-queuing comes back with the old counts (low), and a redelivered last
step may write the final audit entry twice. Contract order: the deleter must understand the job before the API
sends it (deploy the workers first; an older deleter dead-letters it and the user stays deactivated, not purged:
purge again after the rollout).
