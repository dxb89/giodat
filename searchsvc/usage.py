"""Per-tenant daily usage for charts and billing.

`tenant_usage_daily` holds one row per tenant per UTC day:
- snapshots (storage_bytes, files, versions, users): taken when the day is
  rolled up "live", i.e. today's row is refreshed on every housekeeping run and
  freezes at the last run of the day;
- counters (uploads, downloads, searches, asks, llm_tokens): counted from the
  audit log, so re-running a rollup is idempotent and late events are picked up
  by re-rolling yesterday too.

Prometheus can't do this: per-tenant labels would explode its cardinality,
and it isn't a durable store of record.
"""
from __future__ import annotations

import time
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Optional

from .domain import ValidationError

COUNTERS = ("uploads", "downloads", "searches", "asks", "llm_tokens")
SNAPSHOTS = ("storage_bytes", "files", "versions", "users")
MAX_DAYS = 400

# audit action(s) -> counter
ACTION_COUNTERS = {
    "file.upload_started": "uploads", "version.upload_started": "uploads",
    "file.download": "downloads", "search": "searches", "ask": "asks",
}


@dataclass
class UsageDay:
    tenant_id: str
    day: str  # YYYY-MM-DD (UTC)
    storage_bytes: int = 0
    files: int = 0
    versions: int = 0
    users: int = 0
    uploads: int = 0
    downloads: int = 0
    searches: int = 0
    asks: int = 0
    llm_tokens: int = 0


def day_bounds(d: date) -> tuple[float, float]:
    start = datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp()
    return start, start + 86400


class UsageService:
    def __init__(self, repo, clock: Callable[[], float] = time.time):
        self.repo = repo
        self.clock = clock

    def today(self) -> date:
        return datetime.fromtimestamp(self.clock(), tz=timezone.utc).date()

    def rollup(self) -> int:
        """Re-roll yesterday's counters (late events) and today's counters +
        snapshots. Idempotent; safe to run as often as you like."""
        today = self.today()
        n = self.repo.rollup_usage(today - timedelta(days=1), snapshot=False)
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


def usage_row(d: UsageDay) -> dict:
    return asdict(d)
