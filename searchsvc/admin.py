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

import time
from typing import TYPE_CHECKING, Any, Callable, Optional

from .config import Settings
from .domain import (
    AccountStatus,
    Forbidden,
    NotFound,
    TenantStatus,
    User,
    ValidationError,
    decode_cursor,
    encode_cursor,
)
from .identity import Identity, IdentityService
from .messages import acl_message, deletion_message

if TYPE_CHECKING:  # for annotations only
    from .audit import AuditService
    from .domain import Account, Tenant
    from .ports import Repo
    from .usage import UsageService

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

    def _audit(self, tenant_id: str, action: str, actor: Optional[User] = None, **details) -> None:
        if self.audit is None or not tenant_id:
            return
        if actor is None:
            self.audit.record_system(tenant_id, action, **details)
            return
        actor_id = actor.user_id if actor.tenant_id == tenant_id else f"platform:{actor.user_id}"
        self.audit.record(User(user_id=actor_id, tenant_id=tenant_id), action, **details)

    # ------------------------------------------------------------ tenants
    def set_tenant_status(self, tenant_id: str, status: TenantStatus, actor: Optional[User] = None) -> dict:
        if not self.repo.update_tenant(tenant_id, status=status, updated_at=self.clock()):
            raise NotFound(f"tenant {tenant_id} not found")
        self.identity.invalidate(tenant_id=tenant_id)
        self._audit(tenant_id, f"admin.tenant_{status.value}", actor)
        return {"tenant_id": tenant_id, "status": status.value}

    def update_tenant(self, tenant_id: str, quota_bytes: Optional[int] = None, plan: Optional[str] = None,
                      rate_multiplier: Optional[float] = None, name: Optional[str] = None,
                      keep_versions: Optional[int] = None, actor: Optional[User] = None) -> dict:
        fields = {k: v for k, v in dict(quota_bytes=quota_bytes, plan=plan, rate_multiplier=rate_multiplier,
                                        name=name, keep_versions=keep_versions).items() if v is not None}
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
        if not self.repo.update_tenant(tenant_id, updated_at=self.clock(), **fields):
            raise NotFound(f"tenant {tenant_id} not found")
        self.identity.invalidate(tenant_id=tenant_id)
        self._audit(tenant_id, "admin.tenant_update", actor, **fields)
        return {"tenant_id": tenant_id, **fields}

    # ------------------------------------------------------------ users
    def set_user_status(self, user_id: str, status: AccountStatus, actor: Optional[User] = None) -> dict:
        if not self.repo.update_account(user_id, status=status):
            raise NotFound(f"user {user_id} not found")
        self.identity.invalidate(user_id=user_id)
        acct = self.repo.get_account(user_id)
        self._audit(acct.tenant_id if acct else "", f"admin.user_{status.value}", actor, target_user=user_id)
        return {"user_id": user_id, "status": status.value}

    def purge_user(self, user_id: str, actor: Optional[User] = None) -> dict:
        """Offboarding / erasure: deactivate, delete all owned files, revoke
        every share granted to the user."""
        account = self.repo.get_account(user_id)
        if account is None:
            raise NotFound(f"user {user_id} not found")
        self.set_user_status(user_id, AccountStatus.DEACTIVATED, actor)

        deleted = 0
        for rec in self.repo.files_owned_by(user_id):
            versions = self.repo.list_versions(rec.file_id)
            msg = deletion_message(self.s.topics.deleted, rec.file_id, versions, scope="file")
            if self.repo.delete_file(rec.file_id, outbox=[msg], reason="owner purged"):
                deleted += 1

        revoked = 0
        for file_id in self.repo.files_shared_with(user_id):
            if self.repo.remove_share(file_id, user_id, outbox=[acl_message(self.s.topics.acl, file_id)]):
                revoked += 1
        self._audit(account.tenant_id, "admin.user_purge", actor, target_user=user_id,
                    files_deleted=deleted, shares_revoked=revoked)
        return {"user_id": user_id, "files_deleted": deleted, "shares_revoked": revoked}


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
        return {"tenants": [tenant_public(t) for t in page["items"]], "next_cursor": page["next_cursor"]}

    def get_tenant(self, ident: Identity, tenant_id: str) -> dict:
        self._check(ident)
        tenant = self.repo.get_tenant(tenant_id)
        if tenant is None:
            raise NotFound("tenant not found")
        return {"tenant": tenant_public(tenant), "stats": self.repo.tenant_stats(tenant_id)}

    def update_tenant(self, ident: Identity, tenant_id: str, changes: dict) -> dict:
        self._check(ident)
        allowed = {"quota_bytes", "plan", "rate_multiplier", "name", "keep_versions"}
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
