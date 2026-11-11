"""Resolve a verified token principal into a known tenant + user.

- Just-in-time provisioning: the first valid token for an unknown tenant/user
  creates the rows (no separate signup; the IdP stays the source of truth).
- Enforcement: suspended tenants and deactivated users get 403 even though
  their token is still valid.
- A short in-process TTL cache keeps this off the hot path: one DB lookup per
  user per `identity_cache_ttl_s`. A change made here is broadcast (`Invalidations`, Redis) so every API process
  drops it at once; the TTL bounds what a lost broadcast or a change made elsewhere leaves cached.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

from .config import RateLimit, Settings
from .domain import (
    Account,
    AccountStatus,
    Conflict,
    Forbidden,
    Tenant,
    TenantStatus,
    User,
    normalize_email,
)
from .ports import DirectoryRepo, Invalidations


@dataclass
class Identity:
    user: User
    tenant: Tenant
    account: Account

    is_admin: bool = False  # tenant admin (own tenant)
    is_platform_admin: bool = False  # operator (all tenants)

    def scale(self, limit: RateLimit) -> RateLimit:
        """Apply the tenant's plan multiplier to a rate limit."""
        m = self.tenant.rate_multiplier
        if m == 1.0:
            return limit
        return RateLimit(per_minute=limit.per_minute * m, burst=max(1, int(round(limit.burst * m))))


class IdentityService:
    # Entries are only ever replaced, never expired out, so without a cap the
    # cache would hold every user a process has seen. When full it's emptied:
    # cheap (one DB read per user afterwards) and never O(n) per request.
    MAX_CACHE = 10_000

    def __init__(self, settings: Settings, directory: DirectoryRepo,
                 clock: Callable[[], float] = time.time, invalidations: Optional[Invalidations] = None):
        self.s = settings
        self.directory = directory
        self.clock = clock
        self._cache: dict[tuple[str, str], tuple[float, Tenant, Account]] = {}
        self._lock = threading.Lock()
        self._generation = 0   # bumped by every eviction: a load an eviction overtook isn't cached
        self.invalidations = invalidations
        if invalidations is not None:
            invalidations.subscribe(self._evict)   # what other processes change

    def resolve(self, user: User) -> Identity:
        key = (user.tenant_id, user.user_id)
        now = self.clock()
        with self._lock:
            hit = self._cache.get(key)
            generation = self._generation
        if hit and hit[0] > now:
            tenant, account = hit[1], hit[2]
        else:
            tenant, account = self._load(user, now)
            with self._lock:
                if self._generation == generation:   # else a change landed while loading: don't keep what we read
                    if len(self._cache) >= self.MAX_CACHE:
                        self._cache.clear()
                    self._cache[key] = (now + self.s.identity_cache_ttl_s, tenant, account)

        if tenant.status != TenantStatus.ACTIVE:
            raise Forbidden("organisation is suspended", code="tenant_suspended")
        if account.status != AccountStatus.ACTIVE:
            raise Forbidden("account is deactivated", code="account_deactivated")
        return Identity(user=user, tenant=tenant, account=account,
                        is_admin=self.s.jwt_admin_role in user.roles,
                        is_platform_admin=self.s.jwt_platform_admin_role in user.roles)

    def _load(self, user: User, now: float) -> tuple[Tenant, Account]:
        tenant = self.directory.get_tenant(user.tenant_id)
        if tenant is None:
            self.directory.create_tenant(Tenant(
                tenant_id=user.tenant_id, name=user.tenant_id,
                quota_bytes=self.s.tenant_quota_bytes, created_at=now, updated_at=now))
            tenant = self.directory.get_tenant(user.tenant_id)

        email = normalize_email(user.email)
        account = self.directory.get_account(user.user_id)
        if account is None:
            self.directory.create_account(Account(
                user_id=user.user_id, tenant_id=user.tenant_id, email=email,
                display_name=user.name or "", created_at=now, last_seen_at=now))
            account = self.directory.get_account(user.user_id)
        elif account.tenant_id != user.tenant_id:
            # a `sub` is bound to one tenant; a token claiming another is suspicious
            raise Forbidden("user does not belong to this organisation", code="wrong_tenant")
        else:
            changes = {}
            if email and email != account.email:
                changes["email"] = email
            if user.name and user.name != account.display_name:
                changes["display_name"] = user.name
            if now - account.last_seen_at > self.s.last_seen_resolution_s:
                changes["last_seen_at"] = now  # coarse: avoid a write per request
            if changes:
                try:
                    self.directory.update_account(user.user_id, **changes)
                except Conflict:
                    # another account in the tenant holds that address (unique per
                    # tenant): keep ours, as create_account does, and apply the rest
                    changes.pop("email")
                    if changes:
                        self.directory.update_account(user.user_id, **changes)
                account = self.directory.get_account(user.user_id)
        # created above when missing; only a concurrent purge could remove them in between
        assert tenant is not None and account is not None, user
        return tenant, account

    def invalidate(self, tenant_id: Optional[str] = None, user_id: Optional[str] = None) -> None:
        """After a change: drop it here and, through the broadcast, in every other API process."""
        self._evict(tenant_id, user_id)
        if self.invalidations is not None:
            self.invalidations.publish(tenant_id, user_id)

    def _evict(self, tenant_id: Optional[str], user_id: Optional[str]) -> None:
        with self._lock:
            self._generation += 1
            for key in list(self._cache):
                if (tenant_id is None or key[0] == tenant_id) and (user_id is None or key[1] == user_id):
                    del self._cache[key]
