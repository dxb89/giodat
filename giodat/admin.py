"""Administration.

Three layers:
- AdminService       the actions themselves (no authorization); used by the CLI.
- TenantAdmin        what a tenant admin may do, scoped to their own tenant.
- PlatformAdmin      what a platform operator may do, across tenants.

Every action is audited in the *target* tenant's log: actor `system` for the
CLI, the admin's user id for tenant admins, `platform:<user id>` for platform
operators (so a tenant can see when the platform changed their account).

Suspensions/deactivations are enforced by IdentityService on every request
(within identity_cache_ttl_s). Purging a user deletes everything they own
through the normal delete path, so the index and storage are cleaned by the
deleter worker exactly like a user-initiated delete.
"""
from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any, Callable, Optional

from . import metrics
from .config import Settings
from .domain import (
    AccountStatus,
    AuditEvent,
    Forbidden,
    NotFound,
    TenantStatus,
    User,
    ValidationError,
    decode_cursor,
    encode_cursor,
)
from .ending import end_file
from .identity import Identity, IdentityService
from .messages import acl_message, purge_message
from .obs import log_fields

if TYPE_CHECKING:  # for annotations only
    from .audit import AuditService
    from .domain import Account, Tenant
    from .ports import Repo
    from .usage import UsageService

log = logging.getLogger(__name__)

MAX_PAGE = 200


def _uncursor(cursor: Optional[str]) -> Optional[str]:
    return decode_cursor(cursor, lambda d: str(d["after"]))


def _page(items: list, limit: int, key: Callable[[Any], str]) -> dict:
    more = len(items) > limit
    items = items[:limit]
    return {"items": items, "next_cursor": encode_cursor({"after": key(items[-1])}) if more and items else None}


def tenant_public(t: Tenant, used_bytes: Optional[int] = None) -> dict:
    used = t.used_bytes if used_bytes is None else used_bytes
    return {"tenant_id": t.tenant_id, "name": t.name, "plan": t.plan, "status": t.status.value,
            "quota_bytes": t.quota_bytes, "used_bytes": used,
            "used_pct": round(100.0 * used / t.quota_bytes, 2) if t.quota_bytes else None,
            "rate_multiplier": t.rate_multiplier, "keep_versions": t.keep_versions,
            "created_at": t.created_at}


def operator_tenant(t: Tenant) -> dict:
    """What operators see of a tenant: tenant_public plus its link to the billing provider (ADR 53)."""
    return {**tenant_public(t), "billing_customer_id": t.billing_customer_id}


def account_public(a: Account) -> dict:
    return {"user_id": a.user_id, "email": a.email, "display_name": a.display_name,
            "status": a.status.value, "created_at": a.created_at, "last_seen_at": a.last_seen_at}


class AdminService:
    def __init__(self, settings: Settings, repo: Repo, identity: IdentityService,
                 clock: Callable[[], float] = time.time, audit: Optional[AuditService] = None):
        self.s = settings
        self.repo = repo
        self.identity = identity
        self.clock = clock
        self.audit = audit

    def _event(self, tenant_id: str, action: str, actor: Optional[User] = None, **details) -> list[AuditEvent]:
        """The event for the repo method making the change (all-or-nothing: audit.py's write policy)."""
        if actor is None:
            actor_id = "system"
        else:
            actor_id = actor.user_id if actor.tenant_id == tenant_id else f"platform:{actor.user_id}"
        return [self.audit.event(User(user_id=actor_id, tenant_id=tenant_id), action, **details)] if self.audit else []

    def _written(self, events: list[AuditEvent]) -> None:
        if self.audit:
            self.audit.written(events)

    # ------------------------------------------------------------ tenants
    def set_tenant_status(self, tenant_id: str, status: TenantStatus, actor: Optional[User] = None) -> dict:
        events = self._event(tenant_id, f"admin.tenant_{status.value}", actor)
        if not self.repo.update_tenant(tenant_id, events, status=status, updated_at=self.clock()):
            raise NotFound(f"tenant {tenant_id} not found")
        self._written(events)
        self.identity.invalidate(tenant_id=tenant_id)
        return {"tenant_id": tenant_id, "status": status.value}

    def update_tenant(self, tenant_id: str, quota_bytes: Optional[int] = None, plan: Optional[str] = None,
                      rate_multiplier: Optional[float] = None, name: Optional[str] = None,
                      keep_versions: Optional[int] = None, actor: Optional[User] = None,
                      billing_customer_id: Optional[str] = None) -> dict:
        fields: dict[str, object] = {k: v for k, v in dict(
            quota_bytes=quota_bytes, plan=plan, rate_multiplier=rate_multiplier, name=name,
            keep_versions=keep_versions).items() if v is not None}
        if billing_customer_id is not None:   # operators only (PlatformAdmin); "" unlinks
            if not isinstance(billing_customer_id, str) or len(billing_customer_id) > 200 or \
                    any(ch.isspace() or not ch.isprintable() for ch in billing_customer_id):
                raise ValidationError("billing_customer_id: up to 200 printable characters, no spaces")
            fields["billing_customer_id"] = billing_customer_id or None
        if keep_versions is not None and keep_versions < 0:
            raise ValidationError("keep_versions must be >= 0")
        if not fields:
            raise ValidationError("nothing to update")
        if quota_bytes is not None and quota_bytes <= 0:
            raise ValidationError("quota must be positive")
        if rate_multiplier is not None and not 0 < rate_multiplier <= 100:
            raise ValidationError("rate multiplier must be in (0, 100]")
        if plan is not None and not plan.strip():
            raise ValidationError("plan must not be empty")
        events = self._event(tenant_id, "admin.tenant_update", actor, **fields)
        if not self.repo.update_tenant(tenant_id, events, updated_at=self.clock(), **fields):
            raise NotFound(f"tenant {tenant_id} not found")
        self._written(events)
        self.identity.invalidate(tenant_id=tenant_id)
        return {"tenant_id": tenant_id, **fields}

    # ------------------------------------------------------------ users
    def set_user_status(self, user_id: str, status: AccountStatus, actor: Optional[User] = None) -> dict:
        # reactivating withdraws a purge request: a purge message still queued (or replayed) then finds none
        withdrawn = {"purge_requested_at": None} if status == AccountStatus.ACTIVE else {}
        acct = self.repo.get_account(user_id)   # its tenant, for the event: a user never changes tenant
        events = self._event(acct.tenant_id, f"admin.user_{status.value}", actor, target_user=user_id) if acct else []
        if acct is None or not self.repo.update_account(user_id, events, status=status, **withdrawn):
            raise NotFound(f"user {user_id} not found")
        self._written(events)
        self.identity.invalidate(user_id=user_id)
        return {"user_id": user_id, "status": status.value}

    # files (or shares) one purge message handles: a few seconds of work, well within a handler's time budget
    PURGE_BATCH = 200

    def purge_user(self, user_id: str, actor: Optional[User] = None) -> dict:
        """Offboarding / erasure (GLOSSARY "Purge"): the user is deactivated at once; deleting every file they own
        and revoking every share granted to them is a job for the deleter worker (purge_step), so a user with
        thousands of files can't time the request out. Its audit entry, with the counts, comes when it's done."""
        account = self.repo.get_account(user_id)
        if account is None:
            raise NotFound(f"user {user_id} not found")
        # the job first, with its mark on the user (the deleter's proof that someone asked): should this request die
        # before deactivating, the job deactivates too
        events = self._event(account.tenant_id, "admin.user_purge", actor, target_user=user_id)
        self.repo.request_purge(user_id, time.time(),
                                [purge_message(self.s.topics.deleted, user_id, account.tenant_id, actor)], audit=events)
        self._written(events)
        self.set_user_status(user_id, AccountStatus.DEACTIVATED, actor)
        return {"user_id": user_id, "status": "purging"}

    def purge_step(self, payload: dict) -> None:
        """One step of a purge (the deleter): up to PURGE_BATCH of the user's files ended, then shares revoked, the
        rest re-queued. Idempotent: ended files and revoked shares are no longer listed, so the deletions happen once.
        The counts are best effort: a step that crashes after ending files but before re-queuing is redelivered with
        the old counts (those files aren't listed again, so the counts come out low), and a step run twice may write
        the final audit entry twice."""
        user_id = payload["purge_user"]
        account = self.repo.get_account(user_id)
        if account is None:
            return
        if account.purge_requested_at is None or account.tenant_id != payload.get("tenant_id"):
            # nobody asked (Postgres holds no request for this user in this tenant): forged, or a bug. Never act
            metrics.DELETIONS_REFUSED.inc(kind="purge")
            log.warning("purge: refused, no request recorded", extra=log_fields(user_id=user_id))
            return
        actor = User(user_id=payload["actor"][0], tenant_id=payload["actor"][1]) if payload.get("actor") else None
        if account.status != AccountStatus.DEACTIVATED:
            self.set_user_status(user_id, AccountStatus.DEACTIVATED, actor)
        deleted, revoked = int(payload.get("files_deleted", 0)), int(payload.get("shares_revoked", 0))
        # shortcut: lists every remaining file per step (quadratic in a user's files over the whole job); fine for
        # thousands, page through the repo if a user ever owns millions
        owned = self.repo.files_owned_by(user_id)
        for rec in owned[:self.PURGE_BATCH]:
            if end_file(self.repo, self.s, rec.file_id, self.repo.list_versions(rec.file_id), reason="owner purged"):
                deleted += 1
        more = len(owned) > self.PURGE_BATCH
        if not more:
            budget = self.PURGE_BATCH - len(owned)
            shared = self.repo.files_shared_with(user_id)
            for file_id in shared[:budget]:
                if self.repo.remove_share(file_id, user_id, outbox=[acl_message(self.s.topics.acl, file_id)]):
                    revoked += 1
            more = len(shared) > budget
        if more:
            self.repo.enqueue([purge_message(self.s.topics.deleted, user_id, account.tenant_id, actor,
                                             files_deleted=deleted, shares_revoked=revoked)])
            return
        # their seats keep only the day they were erased: lists keep their length, counts match (ADR 53)
        events = self._event(account.tenant_id, "admin.user_purge_done", actor, target_user=user_id,
                             files_deleted=deleted, shares_revoked=revoked)
        self.repo.erase_seats(user_id, time.strftime("%Y-%m-%d", time.gmtime(self.clock())), audit=events)
        self._written(events)

class TenantAdmin:
    """Tenant admins manage *their own* tenant only (tenant_admin role)."""

    def __init__(self, admin: AdminService, repo: Repo, usage: UsageService):
        self.admin = admin
        self.repo = repo
        self.usage_service = usage

    @staticmethod
    def _check(ident: Identity) -> None:
        if not ident.is_admin:
            raise Forbidden("this needs the tenant admin role")

    def _target(self, ident: Identity, user_id: str) -> Account:
        acct = self.repo.get_account(user_id)
        if acct is None or acct.tenant_id != ident.user.tenant_id:
            raise NotFound("user not found")  # never reveal users of other tenants
        return acct

    def overview(self, ident: Identity) -> dict:
        self._check(ident)
        tenant = self.repo.get_tenant(ident.user.tenant_id)
        if tenant is None:
            raise NotFound("tenant not found")
        stats = self.repo.tenant_stats(tenant.tenant_id)
        return {"tenant": tenant_public(tenant), "stats": stats}

    def list_users(self, ident: Identity, status: Optional[str] = None, q: Optional[str] = None,
                   limit: int = 50, cursor: Optional[str] = None) -> dict:
        self._check(ident)
        if status not in (None, "active", "deactivated"):
            raise ValidationError("status must be active or deactivated")
        limit = max(1, min(int(limit), MAX_PAGE))
        rows = self.repo.list_accounts(ident.user.tenant_id, status=status, q=(q or "").strip() or None,
                                       after=_uncursor(cursor), limit=limit + 1)
        page = _page(rows, limit, key=lambda a: a.user_id)
        return {"users": [account_public(a) for a in page["items"]], "next_cursor": page["next_cursor"]}

    def set_user_status(self, ident: Identity, user_id: str, status: AccountStatus) -> dict:
        self._check(ident)
        self._target(ident, user_id)
        if user_id == ident.user.user_id and status != AccountStatus.ACTIVE:
            raise ValidationError("you can't deactivate yourself")
        return self.admin.set_user_status(user_id, status, actor=ident.user)

    def purge_user(self, ident: Identity, user_id: str, confirm: str) -> dict:
        self._check(ident)
        self._target(ident, user_id)
        if user_id == ident.user.user_id:
            raise ValidationError("you can't purge yourself")
        if confirm != user_id:
            raise ValidationError("confirm must repeat the user id")  # destructive: typed confirmation
        return self.admin.purge_user(user_id, actor=ident.user)

    def usage(self, ident: Identity, days: int = 30) -> dict:
        self._check(ident)
        return self.usage_service.series(ident.user.tenant_id, days)


class PlatformAdmin:
    """Platform operators (platform_admin role) manage every tenant. Serve
    these routes only from an internal API instance (PLATFORM_API_ENABLED)."""

    def __init__(self, admin: AdminService, repo: Repo, usage: UsageService):
        self.admin = admin
        self.repo = repo
        self.usage_service = usage

    @staticmethod
    def _check(ident: Identity) -> None:
        if not ident.is_platform_admin:
            raise Forbidden("this needs the platform admin role")

    def list_tenants(self, ident: Identity, q: Optional[str] = None, status: Optional[str] = None,
                     limit: int = 50, cursor: Optional[str] = None) -> dict:
        self._check(ident)
        if status not in (None, "active", "suspended"):
            raise ValidationError("status must be active or suspended")
        limit = max(1, min(int(limit), MAX_PAGE))
        rows = self.repo.list_tenants(q=(q or "").strip() or None, status=status, after=_uncursor(cursor),
                                      limit=limit + 1)
        page = _page(rows, limit, key=lambda t: t.tenant_id)
        return {"tenants": [operator_tenant(t) for t in page["items"]], "next_cursor": page["next_cursor"]}

    def get_tenant(self, ident: Identity, tenant_id: str) -> dict:
        self._check(ident)
        tenant = self.repo.get_tenant(tenant_id)
        if tenant is None:
            raise NotFound("tenant not found")
        return {"tenant": operator_tenant(tenant), "stats": self.repo.tenant_stats(tenant_id)}

    def update_tenant(self, ident: Identity, tenant_id: str, changes: dict) -> dict:
        self._check(ident)
        allowed = {"quota_bytes", "plan", "rate_multiplier", "name", "keep_versions", "billing_customer_id"}
        unknown = set(changes) - allowed
        if unknown:
            raise ValidationError(f"unknown fields: {', '.join(sorted(unknown))}")
        self.admin.update_tenant(tenant_id, actor=ident.user, **changes)
        return self.get_tenant(ident, tenant_id)

    def set_status(self, ident: Identity, tenant_id: str, status: TenantStatus) -> dict:
        self._check(ident)
        if tenant_id == ident.user.tenant_id and status == TenantStatus.SUSPENDED:
            raise ValidationError("you can't suspend your own tenant")
        return self.admin.set_tenant_status(tenant_id, status, actor=ident.user)

    def usage(self, ident: Identity, tenant_id: Optional[str], days: int = 30) -> dict:
        self._check(ident)
        if tenant_id is not None and self.repo.get_tenant(tenant_id) is None:
            raise NotFound("tenant not found")
        return self.usage_service.series(tenant_id, days)
