"""Per-tenant daily usage for charts and billing.

`tenant_usage_daily` holds one row per tenant per UTC day:
- snapshots (storage_bytes, files, versions, users): taken when the day is
  rolled up "live", i.e. today's row is refreshed on every housekeeping run and
  freezes at the last run of the day. The next day's re-roll lowers its storage
  to the bytes held at the day's end (arrived, still live), and gives a day with
  no run storage 0: billing never counts bytes a day didn't hold (ADR 62);
- counters (uploads, downloads, searches, asks, llm_tokens): counted from the
  audit log, so re-running a rollup is idempotent and late events are picked up
  by re-rolling yesterday too.

Prometheus can't do this: per-tenant labels would explode its cardinality,
and it isn't a durable store of record.
"""
from __future__ import annotations

import time
from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Callable, Optional

from .domain import COUNTERS, SNAPSHOTS, ValidationError, period_bounds, seat_label

if TYPE_CHECKING:  # for annotations only
    from .ports import AdminRepo

MAX_DAYS = 400


class UsageService:
    def __init__(self, repo: AdminRepo, clock: Callable[[], float] = time.time):
        self.repo = repo
        self.clock = clock

    @staticmethod
    def period_days(period: str) -> tuple[str, str]:
        """A billing period ('YYYY-MM', a calendar month in UTC) as its first and last day."""
        first, nxt = period_bounds(period)
        return first.isoformat(), (nxt - timedelta(days=1)).isoformat()

    def ai_tokens(self, tenant_id: str, period: str) -> dict[str, tuple[int, int]]:
        """The AI meters so far: model -> (input, output) tokens in the billing period."""
        return self.repo.list_ai_tokens(tenant_id, *self.period_days(period))

    def seats(self, tenant_id: str, period: str) -> list[str]:
        """The seats so far: the tenant's users who acted in the billing period (a purged user only as when)."""
        return [seat_label(u, e) for u, e in self.repo.list_seats(tenant_id, period)]

    def seat_entries(self, tenant_id: str, period: str) -> list[tuple[Optional[str], Optional[str]]]:
        """The seats so far as (user_id, None) or (None, erased on): what the close freezes."""
        return self.repo.list_seats(tenant_id, period)

    def settle(self, since: date, until: date) -> None:
        """Lower the days' storage to what each tenant held at each day's end (ADR 62): the close does it first, so
        a snapshot no re-roll lowered (housekeeping down from that evening past the next day) isn't billed."""
        self.repo.settle_storage(since, until)

    def today(self) -> date:
        return datetime.fromtimestamp(self.clock(), tz=timezone.utc).date()

    def rollup(self) -> int:
        """Re-roll yesterday's counters (late events) and settle its storage, and
        today's counters + snapshots. Idempotent; safe to run as often as you like."""
        today = self.today()
        yesterday = today - timedelta(days=1)
        n = self.repo.rollup_usage(yesterday, snapshot=False)
        self.repo.settle_storage(yesterday, yesterday)
        n += self.repo.rollup_usage(today, snapshot=True)
        return n

    def series(self, tenant_id: Optional[str], days: int = 30) -> dict:
        """Zero-filled daily series, oldest first. tenant_id=None sums all tenants."""
        try:
            days = int(days)
        except (TypeError, ValueError):
            raise ValidationError("days must be a number") from None
        if not 1 <= days <= MAX_DAYS:
            raise ValidationError(f"days must be between 1 and {MAX_DAYS}")
        until = self.today()
        since = until - timedelta(days=days - 1)
        rows = {r.day: r for r in self.repo.list_usage(tenant_id, since.isoformat(), until.isoformat())}
        points, last_snapshot = [], {k: 0 for k in SNAPSHOTS}
        for i in range(days):
            d = (since + timedelta(days=i)).isoformat()
            row = rows.get(d)
            point = {"day": d}
            for k in COUNTERS:
                point[k] = getattr(row, k) if row else 0
            for k in SNAPSHOTS:
                # snapshots carry forward over days without a rollup (gauge semantics)
                if row:
                    last_snapshot[k] = getattr(row, k)
                point[k] = last_snapshot[k]
            points.append(point)
        totals = {k: sum(p[k] for p in points) for k in COUNTERS}
        return {"tenant_id": tenant_id, "days": days, "since": since.isoformat(), "until": until.isoformat(),
                "points": points, "totals": totals, "latest": {k: points[-1][k] for k in SNAPSHOTS}}
