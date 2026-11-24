"""File sharing within a tenant. Shares live in Postgres (`file_shares`) and
are mirrored into `files.acl`; a `files.acl` event makes the index worker
rewrite the ACL on every Elasticsearch chunk so search respects it."""
from __future__ import annotations

import time
from typing import TYPE_CHECKING, Callable, Optional

from .access import require_file
from .config import Settings
from .domain import (
    AccountStatus,
    Conflict,
    FileRecord,
    NotFound,
    Share,
    User,
    ValidationError,
    normalize_email,
)
from .messages import acl_message
from .ports import Repo

if TYPE_CHECKING:  # for annotations only
    from .audit import AuditService

ROLES = ("viewer", "editor")



class ShareService:
    MAX_SHARES_PER_FILE = 500

    def __init__(self, settings: Settings, repo: Repo, clock: Callable[[], float] = time.time,
                 audit: Optional[AuditService] = None):
        self.s = settings
        self.repo = repo
        self.clock = clock
        self.audit = audit

    def _owned(self, user: User, file_id: str) -> FileRecord:
        return require_file(self.repo, user, file_id, owner=True, owner_only="only the owner can manage sharing")[1]

    def share(self, user: User, file_id: str, body: dict) -> dict:
        self._owned(user, file_id)
        role = str(body.get("role") or "viewer")
        if role not in ROLES:
            raise ValidationError("role must be 'viewer' or 'editor'")
        email = normalize_email(str(body.get("email", "")))
        if not email:
            raise ValidationError("a valid email is required")
        target = self.repo.find_account_by_email(user.tenant_id, email)
        if target is None:
            # same response whether the address is unknown or in another tenant
            raise NotFound("no user with that email in your organisation (they must have signed in once)",
                           code="user_not_found")
        if target.user_id == user.user_id:
            raise ValidationError("you already own this file")
        if target.status != AccountStatus.ACTIVE:
            raise Conflict("that account is deactivated")
        if len(self.repo.list_shares(file_id)) >= self.MAX_SHARES_PER_FILE:
            raise Conflict("too many shares on this file")
        events = [self.audit.event(user, "share.grant", file_id, target_user=target.user_id, role=role)] \
            if self.audit else []
        result = self.repo.add_share(
            Share(file_id=file_id, user_id=target.user_id, granted_by=user.user_id,
                  created_at=self.clock(), role=role),
            outbox=[acl_message(self.s.topics.acl, file_id)], audit=events)
        if result != "unchanged" and self.audit:
            self.audit.written(events)
        return {"file_id": file_id, "created": result == "created", "result": result, "role": role,
                "shared_with": {"user_id": target.user_id, "email": target.email,
                                "display_name": target.display_name}}

    def unshare(self, user: User, file_id: str, target_user_id: str) -> dict:
        self._owned(user, file_id)
        events = [self.audit.event(user, "share.revoke", file_id, target_user=target_user_id)] if self.audit else []
        if not self.repo.remove_share(file_id, target_user_id,
                                      outbox=[acl_message(self.s.topics.acl, file_id)], audit=events):
            raise NotFound("share not found")
        if self.audit:
            self.audit.written(events)
        return {"file_id": file_id, "removed": target_user_id}

    def list(self, user: User, file_id: str) -> dict:
        self._owned(user, file_id)
        shares = self.repo.list_shares(file_id)
        accounts = self.repo.get_accounts([s.user_id for s in shares])
        return {"file_id": file_id, "shares": [
            {"user_id": s.user_id, "role": s.role,
             "email": accounts[s.user_id].email if s.user_id in accounts else None,
             "display_name": accounts[s.user_id].display_name if s.user_id in accounts else "",
             "granted_by": s.granted_by, "created_at": s.created_at}
            for s in shares]}
