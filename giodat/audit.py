"""Audit log: who did what to which file, when, from which request.

Append-only `audit_events` (a trigger blocks UPDATE; DELETE only via the
retention job). Reads are scoped to one tenant and need the tenant-admin role,
except a file's own activity, which its owner and editors can see.

Write policy: reads that hand out data (downloads, search, ask, billing
exports) are fail-closed: if the event can't be written the request fails.
Changes to who may see what or to what is billed (sharing, admin actions,
billing adjustments) are all-or-nothing: their event goes into the change's own
transaction (`event`, then the repo method's `audit` argument), so neither
commits without the other. Other mutations (file uploads, versions, deletes)
are recorded after they commit, so a failed audit write is logged and counted
(giodat_audit_write_errors_total) instead of misreporting a change that did
happen.
"""
from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Callable, Optional, Sequence

from . import metrics
from .domain import AuditEvent, Forbidden, User, decode_cursor, encode_cursor
from .obs import current_trace_id

if TYPE_CHECKING:  # for annotations only
    from .identity import Identity
    from .ports import AuditRepo

log = logging.getLogger(__name__)

AUDIT_ERRORS = metrics.Counter("giodat_audit_write_errors_total", "Audit events that could not be written",
                               ["action"])
AUDIT_EVENTS = metrics.Counter("giodat_audit_events_total", "Audit events written", ["action"])

FAIL_CLOSED = {"file.download", "search", "ask", "billing.export"}
MAX_PAGE = 200


class AuditService:
    def __init__(self, repo: AuditRepo, clock: Callable[[], float] = time.time, record_searches: bool = True):
        self.repo = repo
        self.clock = clock
        self.record_searches = record_searches

    def event(self, user: User, action: str, file_id: Optional[str] = None, **details) -> AuditEvent:
        """An event not yet written: for an all-or-nothing change, the repo method making the change writes it in
        its transaction (its `audit` argument); `written` once that commits."""
        return AuditEvent(tenant_id=user.tenant_id, actor_id=user.user_id, action=action, file_id=file_id,
                          details=details, trace_id=current_trace_id(), created_at=self.clock())

    @staticmethod
    def written(events: Sequence[AuditEvent]) -> None:
        for event in events:
            AUDIT_EVENTS.inc(action=event.action)

    def record(self, user: User, action: str, file_id: Optional[str] = None, **details) -> None:
        """Write an event on its own, after the change: see the module's write policy."""
        if action in ("search", "ask") and not self.record_searches:
            return
        event = self.event(user, action, file_id, **details)
        try:
            self.repo.add_audit(event)
            AUDIT_EVENTS.inc(action=action)
        except Exception:
            AUDIT_ERRORS.inc(action=action)
            if action in FAIL_CLOSED:
                raise
            log.exception("audit write failed for %s", action)

    def record_system(self, tenant_id: str, action: str, file_id: Optional[str] = None, **details) -> None:
        """A system job's event, written on its own (the orphan sweep)."""
        self.record(User(user_id="system", tenant_id=tenant_id), action, file_id=file_id, **details)

    def query(self, ident: Identity, *, file_id: Optional[str] = None, actor_id: Optional[str] = None,
              action: Optional[str] = None, since: Optional[float] = None, until: Optional[float] = None,
              limit: int = 50, cursor: Optional[str] = None) -> dict:
        """The caller's tenant's log; the role check is here, from the resolved identity (like TenantAdmin)."""
        if not ident.is_admin:
            raise Forbidden("the audit log needs the tenant admin role")
        return self._page(ident.user.tenant_id, file_id=file_id, actor_id=actor_id, action=action,
                          since=since, until=until, limit=limit, cursor=cursor)

    def file_activity(self, user: User, file_id: str, limit: int = 50, cursor: Optional[str] = None) -> dict:
        """No access check here: call it through `UploadService.activity`, which checks the role."""
        return self._page(user.tenant_id, file_id=file_id, limit=limit, cursor=cursor)

    def _page(self, tenant_id: str, limit: int, cursor: Optional[str], **filters) -> dict:
        limit = max(1, min(int(limit), MAX_PAGE))
        before_id = decode_cursor(cursor, lambda d: int(d["before"]))
        events = self.repo.list_audit(tenant_id, before_id=before_id, limit=limit + 1, **filters)
        more = len(events) > limit
        events = events[:limit]
        return {"events": [e.public() for e in events],
                "next_cursor": encode_cursor({"before": events[-1].id}) if more and events else None}
