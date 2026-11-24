# 68. Sharing, admin and billing changes commit with their audit event

- Date: 2026-11-24
- Status: Accepted

The audit log recorded a change after it committed, in its own transaction. Data-returning reads fail closed
(invariant 10), but a share granted, a user deactivated or a billing adjustment whose audit write failed stayed made,
with only a log line and `giodat_audit_write_errors_total` to show for it: a gap in exactly the record a tenant admin
or an auditor would look for (who was given access, who changed the quota, who adjusted the bill). Common practice for
a security audit trail: the event is written in the same transaction as the change, so neither exists without the
other.

- **All-or-nothing:** `share.grant`, `share.revoke`, `admin.tenant_<status>`, `admin.tenant_update`,
  `admin.user_<status>`, `admin.user_purge`, `admin.user_purge_done` and `billing.adjustment`. The service builds the
  event (`AuditService.event`) and hands it to the repo method that makes the change (its `audit` argument), as
  `transition` takes its outbox rows (ADR 21: one change, one transaction; no unit of work). A failed event write
  fails the request (500) and changes nothing; in the deleter, a purge's last step is retried.
- **Still best effort** (recorded after the change, failure logged and counted): file uploads, versions, restores,
  cancels and deletes, and the orphan sweep's `storage.orphans_deleted`. They change the owner's own data, the file's
  versions are their own record, and failing an upload because of the audit log would cost more than it protects.
  The user's choice, 2026-11-24.
- **A purge's steps:** the shares a purge revokes step by step have no event each; `admin.user_purge` (with the
  request) and `admin.user_purge_done` (with the counts) frame the job, and a job that stalls shows in RUNBOOK "A user
  purge that never finished".
- **Unchanged:** downloads, searches, asks and billing exports fail closed (invariant 10).

Cost: an audit-log outage (a full disk, a partition missing, ADR 46) now also stops sharing and admin changes, not
only data-returning reads. That is the point: no unrecorded access changes.
