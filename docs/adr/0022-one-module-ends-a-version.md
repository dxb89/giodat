# 22. One module ends a version

- Date: 2026-11-04
- Status: Accepted

- **Why:** eleven places in four modules ended a version (rejected, failed, expired, deleted, pruned, a whole-file
  delete, a purge), and each decided the cleanup itself, three ways: a deletion message in the transaction, a
  storage call after it, a quarantine copy before it. The rule "a dead version's bytes don't outlive it"
  (invariant 6) broke once already (the fourth audit), and `Finalizer._reject` still had a crash window: status
  changed, then the bytes deleted, so a crash in between kept a rejected upload's bytes forever, outside the quota.
- **Decision:** `searchsvc/ending.py` (`end_version`, `end_file`) owns every ending. The cleanup is always a
  deletion message in the ending's own transaction; nothing touches storage at the moment of ending. The one
  exception is content rejected after verification (the scan's verdict): it moves to the quarantine before the
  transition (kept for inspection, expired after 30 days), decided by the status the version leaves, not by a
  flag. A later delete or purge removes that copy too: a delete takes the user's data everywhere.
- **Cost, accepted:** cleanup is asynchronous now. A cancelled, expired or rejected multipart upload frees its
  parts when the deleter runs (seconds), not at once; `cancel` and `delete_version` lost their direct storage
  calls (speed-ups the deleter repeated anyway).
- **Rejected:** a class wired through bootstrap (no state of its own, four constructors and their fixtures to
  change); a `quarantine` flag (the status left already says it); keeping the quarantine move in the scan stage
  ("rejected" would be decided in two modules again).
