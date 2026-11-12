"""Billing (DESIGN_LOG 53, GLOSSARY "Billing"): the close freezes each tenant's meters for a billing period, a few
days after it ends; what's frozen is what's billed, forever, and is never recomputed (the audit log, which the
rollups count from, is pruned). Giodat meters; the billing provider prices and invoices.

Meters: seats (the tenant's users who acted), storage (the daily snapshots averaged over every day of the month, in
decimal GB-months) and AI tokens per model, input and output apart. All read from the usage rollups (usage.py).
"""
from __future__ import annotations

import logging
import time
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, Callable, Mapping, Optional

from . import metrics
from .domain import (
    Adjustment,
    ClosedPeriod,
    Forbidden,
    NotFound,
    User,
    ValidationError,
    parse_adjustment,
    parse_period,
    seat_label,
)

if TYPE_CHECKING:  # for annotations only
    from .audit import AuditService
    from .identity import Identity
    from .ports import AdminRepo, BillingProvider, BillingRepo, DirectoryRepo
    from .usage import UsageService

log = logging.getLogger(__name__)

CLOSE_AFTER_DAYS = 3   # late rollups (yesterday is re-rolled) are in by then


def _days(period: str) -> list[date]:
    first = datetime.strptime(period + "-01", "%Y-%m-%d").date()
    nxt = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
    return [first + timedelta(days=i) for i in range((nxt - first).days)]


def storage_gb_months(snapshots: Mapping[str, int], period: str, before: int,
                      through: Optional[date] = None) -> Decimal:
    """The period's storage: each day's end-of-day bytes averaged over every day of the month, in decimal GB
    (10^9), 3 decimals. A day without a snapshot carries the last one (as the usage chart does); `before` is the
    last value before the month (0 for a tenant created during it: its first days count as zero)."""
    last, total = before, 0
    days = [d for d in _days(period) if through is None or d <= through]   # an open period: the days so far
    for d in days:
        last = snapshots.get(d.isoformat(), last)
        total += last
    return (Decimal(total) / len(days) / Decimal(10**9)).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)


def previous_period(today: date) -> str:
    return (today.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")


class BillingService:
    def __init__(self, repo: BillingRepo, admin_repo: AdminRepo, directory: DirectoryRepo, usage: UsageService,
                 clock: Callable[[], float] = time.time, first_period: str = "",
                 retention_s: float = 10 * 365.25 * 86400, audit: Optional[AuditService] = None,
                 provider: Optional[BillingProvider] = None):
        self.repo = repo
        self.admin_repo = admin_repo
        self.directory = directory
        self.usage = usage
        self.clock = clock
        # BILLING_FIRST_PERIOD: the first month billed (the first full month after release); empty: billing off
        self.first_period = parse_period(first_period) if first_period else ""
        self.retention_s = retention_s   # BILLING_RETENTION_S: accounting rules, typically 7-10 years
        self.audit = audit
        self.provider = provider   # None: closed periods wait (nothing configured to take them)

    def close_due(self) -> int:
        """Close last month once CLOSE_AFTER_DAYS have passed (housekeeping, every run; idempotent)."""
        today = datetime.fromtimestamp(self.clock(), tz=timezone.utc).date()
        if today < today.replace(day=1) + timedelta(days=CLOSE_AFTER_DAYS):
            return 0
        period = previous_period(today)
        if not self.first_period or period < self.first_period:   # 'YYYY-MM' sorts as time does
            return 0
        return self.close(period)

    def close(self, period: str) -> int:
        """Freeze the period's meters for every tenant that existed in it; a tenant already closed is left alone.
        Returns how many tenants were closed now."""
        period = parse_period(period)
        days = _days(period)
        end = datetime.combine(days[-1] + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc).timestamp()
        closed = 0
        for tenant_id in self.repo.tenant_ids_created_before(end):
            if self.repo.get_billing_period(tenant_id, period) is not None:
                continue
            seats = self.usage.seat_entries(tenant_id, period)
            closed += self.repo.close_billing_period(ClosedPeriod(
                tenant_id=tenant_id, period=period, closed_at=self.clock(), seats=len(seats),
                storage_gb_months=self._storage(tenant_id, period, days),
                ai_tokens=self.usage.ai_tokens(tenant_id, period), seat_list=[u for u, _ in seats],
                seat_erased_on=[e for _, e in seats]))
        return closed

    def _storage(self, tenant_id: str, period: str, days: list[date], through: Optional[date] = None) -> Decimal:
        # the month's rows, plus the weeks before it for the value carried in
        rows = self.admin_repo.list_usage(tenant_id, (days[0] - timedelta(days=40)).isoformat(),
                                          days[-1].isoformat())
        first = days[0].isoformat()
        before = [r for r in rows if r.day < first]
        carried = before[-1].storage_bytes if before else 0
        return storage_gb_months({r.day: r.storage_bytes for r in rows if r.day >= first}, period, carried, through)

    def period(self, tenant_id: str, period: str) -> dict:
        """A tenant's meters for a period: frozen once closed, so far until then."""
        period = parse_period(period)
        frozen = self.repo.get_billing_period(tenant_id, period)
        if frozen is not None:
            return {"period": period, "closed": True, "closed_at": frozen.closed_at, "seats": frozen.seats,
                    "seat_list": [seat_label(u, e) for u, e in zip(frozen.seat_list, frozen.seat_erased_on,
                                                                    strict=True)],
                    "storage_gb_months": str(frozen.storage_gb_months),
                    "ai_tokens": {m: {"input": i, "output": o} for m, (i, o) in sorted(frozen.ai_tokens.items())},
                    "pushed": frozen.pushed_at is not None,
                    "adjustments": [_adjustment(a) for a in self.repo.list_adjustments(tenant_id, period)]}
        days = _days(period)
        seats = self.usage.seats(tenant_id, period)
        return {"period": period, "closed": False, "seats": len(seats), "seat_list": seats,
                "storage_gb_months": str(self._storage(tenant_id, period, days, through=self.usage.today())),
                "ai_tokens": {m: {"input": i, "output": o}
                              for m, (i, o) in sorted(self.usage.ai_tokens(tenant_id, period).items())},
                "pushed": False, "adjustments": []}

    # ---------------------------------------------------------------- views (DESIGN_LOG 53: who sees what)
    def _current(self) -> str:
        return datetime.fromtimestamp(self.clock(), tz=timezone.utc).strftime("%Y-%m")

    def _view(self, tenant_id: str, period: Optional[str]) -> dict:
        return {"tenant_id": tenant_id, "period": self.period(tenant_id, period or self._current()),
                "closed_periods": [_summary(p) for p in self.repo.list_billing_periods(tenant_id=tenant_id)]}

    def tenant_view(self, ident: Identity, period: Optional[str] = None) -> dict:
        """A tenant admin's own tenant: a period (the current one by default: so far) and the closed periods.
        Quantities only: prices are the provider's, and so is the customer link."""
        if not ident.is_admin:
            raise Forbidden("this needs the tenant admin role")
        return self._view(ident.user.tenant_id, period)

    def operator_view(self, ident: Identity, tenant_id: str, period: Optional[str] = None) -> dict:
        if not ident.is_platform_admin:
            raise Forbidden("this needs the platform admin role")
        tenant = self.directory.get_tenant(tenant_id)
        if tenant is None:
            raise NotFound("tenant not found")
        return {**self._view(tenant_id, period), "billing_customer_id": tenant.billing_customer_id}

    def overview(self, ident: Identity, period: str) -> dict:
        """Operators: every tenant's frozen numbers for a period, with whether it's linked and pushed."""
        if not ident.is_platform_admin:
            raise Forbidden("this needs the platform admin role")
        period = parse_period(period)
        rows = []
        # shortcut: one tenant lookup per row, fine for hundreds of tenants; join in list_billing_periods past that
        for p in self.repo.list_billing_periods(period=period):
            tenant = self.directory.get_tenant(p.tenant_id)
            rows.append({**_summary(p), "tenant_id": p.tenant_id,
                         "linked": bool(tenant is not None and tenant.billing_customer_id)})
        return {"period": period, "tenants": rows}

    def add_adjustment(self, ident: Identity, tenant_id: str, period: str, meter: object, amount: object,
                       reason: object) -> dict:
        """An operator's correction to a closed period (GLOSSARY "Adjustment"): recorded apart with its reason, never
        an edit of the frozen numbers; audited in the tenant. Tenant admins see them but never make them."""
        if not ident.is_platform_admin:
            raise Forbidden("adjustments are recorded by operators")
        period = parse_period(period)
        meter, value, reason = parse_adjustment(meter, amount, reason)
        if self.repo.get_billing_period(tenant_id, period) is None:
            raise ValidationError("only a closed period can be adjusted")
        actor = f"platform:{ident.user.user_id}"
        adjustment = Adjustment(tenant_id=tenant_id, period=period, meter=meter, amount=value, reason=reason,
                                actor_id=actor, created_at=self.clock())
        self.repo.add_adjustment(adjustment)
        if self.audit is not None:
            self.audit.record(User(user_id=actor, tenant_id=tenant_id), "billing.adjustment", period=period,
                              meter=meter, amount=str(value), reason=reason)
        return _adjustment(adjustment)

    def push_due(self) -> int:
        """Push every closed, unpushed period of a linked tenant: one report per meter, keyed tenant:period:meter
        (a retry is a no-op at the provider), then marked pushed. A failure leaves the period for the next run
        (housekeeping): the close never waits for the provider. Returns the periods pushed now."""
        pending = self.repo.unpushed_billing_periods()
        linked = [(p, customer) for p, customer in pending if customer]
        metrics.BILLING_UNPUSHED_OLDEST.set(max((self.clock() - p.closed_at for p, _ in linked), default=0))
        if self.provider is None:
            return 0
        pushed = 0
        for p, customer in linked:
            try:
                for meter, quantity in meters(p):
                    self.provider.report(customer, p.period, meter, quantity, f"{p.tenant_id}:{p.period}:{meter}")
            except Exception:  # noqa: BLE001 - the provider down or refusing: retried next run, alerted on
                metrics.BILLING_PUSH_FAILED.inc()
                log.warning("billing: push of %s %s failed; retried next run", p.tenant_id, p.period, exc_info=True)
                continue
            self.repo.mark_billing_pushed(p.tenant_id, p.period, self.clock())
            pushed += 1
        return pushed

    def purge_old(self) -> int:
        """Retention: closed periods (and their adjustments) older than BILLING_RETENTION_S go (housekeeping)."""
        return self.repo.purge_billing(self.clock() - self.retention_s)


def meters(p: ClosedPeriod) -> list[tuple[str, str]]:
    """A closed period's meters as (name, quantity) for the provider: seats, storage, ai_input:<model>,
    ai_output:<model> (the names adjustments use too)."""
    out = [("seats", str(p.seats)), ("storage", str(p.storage_gb_months))]
    for model, (i, o) in sorted(p.ai_tokens.items()):
        out += [(f"ai_input:{model}", str(i)), (f"ai_output:{model}", str(o))]
    return out


def _summary(p: ClosedPeriod) -> dict:
    return {"period": p.period, "closed_at": p.closed_at, "seats": p.seats,
            "storage_gb_months": str(p.storage_gb_months),
            "ai_tokens": {m: {"input": i, "output": o} for m, (i, o) in sorted(p.ai_tokens.items())},
            "pushed": p.pushed_at is not None}


def _adjustment(a: Adjustment) -> dict:
    return {"period": a.period, "meter": a.meter, "amount": str(a.amount), "reason": a.reason,
            "actor_id": a.actor_id, "created_at": a.created_at}
