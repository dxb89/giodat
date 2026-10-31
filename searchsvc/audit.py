"""Audit log: who did what to which file, when, from which request.

Append-only `audit_events` (a trigger blocks UPDATE; DELETE only via the
retention job). Reads are scoped to one tenant and need the tenant-admin role,
except a file's own activity, which its owner and editors can see.

Write policy: reads that hand out data (downloads, search, ask) are
fail-closed: if the event can't be written the request fails. Mutations are
recorded after they commit, so a failed audit write is logged and counted
(searchsvc_audit_write_errors_total) instead of misreporting a change that did
happen.
"""
from __future__ import annotations

import base64
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

from . import metrics
from .domain import Forbidden, User, ValidationError
from .obs import current_trace_id

log = logging.getLogger(__name__)

AUDIT_ERRORS = metrics.Counter("searchsvc_audit_write_errors_total", "Audit events that could not be written",
                               ["action"])
AUDIT_EVENTS = metrics.Counter("searchsvc_audit_events_total", "Audit events written", ["action"])

FAIL_CLOSED = {"file.download", "search", "ask"}
MAX_PAGE = 200


@dataclass
class AuditEvent:
    tenant_id: str
    actor_id: str
    action: str
    file_id: Optional[str] = None
    details: dict = field(default_factory=dict)
    trace_id: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    id: Optional[int] = None

    def public(self) -> dict:
        return {"id": self.id, "at": self.created_at, "actor": self.actor_id, "action": self.action,
                "file_id": self.file_id, "details": self.details, "trace_id": self.trace_id}


def _cursor(event_id: int) -> str:
    return base64.urlsafe_b64encode(json.dumps({"before": event_id}).encode()).decode()


def _uncursor(cursor: Optional[str]) -> Optional[int]:
    if not cursor:
        return None
    try:
        return int(json.loads(base64.urlsafe_b64decode(cursor.encode()))["before"])
    except (ValueError, KeyError, TypeError):
        raise ValidationError("invalid cursor") from None


class AuditService:
    def __init__(self, repo, clock: Callable[[], float] = time.time, record_searches: bool = True):
        self.repo = repo
        self.clock = clock
        self.record_searches = record_searches

    def record(self, user: User, action: str, file_id: Optional[str] = None, **details) -> None:
        if action in ("search", "ask") and not self.record_searches:
            return
        event = AuditEvent(tenant_id=user.tenant_id, actor_id=user.user_id, action=action, file_id=file_id,
                           details=details, trace_id=current_trace_id(), created_at=self.clock())
        try:
            self.repo.add_audit(event)
            AUDIT_EVENTS.inc(action=action)
        except Exception:
            AUDIT_ERRORS.inc(action=action)
            if action in FAIL_CLOSED:
                raise
            log.exception("audit write failed for %s", action)

    def record_system(self, tenant_id: str, action: str, file_id: Optional[str] = None, **details) -> None:
        """Operator/system actions (admin CLI, retention)."""
        self.record(User(user_id="system", tenant_id=tenant_id), action, file_id=file_id, **details)

    def query(self, user: User, *, is_admin: bool, file_id: Optional[str] = None, actor_id: Optional[str] = None,
              action: Optional[str] = None, since: Optional[float] = None, until: Optional[float] = None,
              limit: int = 50, cursor: Optional[str] = None) -> dict:
        if not is_admin:
            raise Forbidden("the audit log needs the tenant admin role")
        return self._page(user.tenant_id, file_id=file_id, actor_id=actor_id, action=action,
                          since=since, until=until, limit=limit, cursor=cursor)

    def file_activity(self, user: User, file_id: str, limit: int = 50, cursor: Optional[str] = None) -> dict:
        """Caller must already be authorised for the file (owner/editor)."""
        return self._page(user.tenant_id, file_id=file_id, limit=limit, cursor=cursor)

    def _page(self, tenant_id: str, limit: int, cursor: Optional[str], **filters) -> dict:
        limit = max(1, min(int(limit), MAX_PAGE))
        events = self.repo.list_audit(tenant_id, before_id=_uncursor(cursor), limit=limit + 1, **filters)
        more = len(events) > limit
        events = events[:limit]
        return {"events": [e.public() for e in events],
                "next_cursor": _cursor(events[-1].id) if more and events else None}
