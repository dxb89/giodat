"""Billing (DESIGN_LOG 53): the close freezes each tenant's meters for a billing period. Through the services and
ports, so every test runs on both repositories (the `c` fixture)."""
import time
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from helpers import drain, upload

from giodat.billing import storage_gb_months
from giodat.domain import User

ALICE = User(user_id="alice", tenant_id="acme", email="alice@acme.com", roles=("tenant_admin",))
BOB = User(user_id="bob", tenant_id="acme", email="bob@acme.com")


def ts(d: str, hour: int = 12) -> float:
    return datetime.strptime(d, "%Y-%m-%d").replace(hour=hour, tzinfo=timezone.utc).timestamp()


# ------------------------------------------------------------------ storage: a pure function
def test_storage_is_the_daily_average_over_every_day_of_the_month_in_decimal_gb_months():
    # 30 days: 3 GB for the first 10 days, then 6 GB: (10*3 + 20*6) / 30 = 5
    days = {f"2026-11-{d:02d}": (3 if d <= 10 else 6) * 10**9 for d in range(1, 31)}
    assert storage_gb_months(days, "2026-11", before=0) == Decimal("5.000")


def test_a_day_without_a_snapshot_carries_the_last_one_and_days_before_the_tenant_count_zero():
    # nothing before the 21st (the tenant was created then); 9 GB on the 21st, no rows after: carried to the 30th
    assert storage_gb_months({"2026-11-21": 9 * 10**9}, "2026-11", before=0) == Decimal("3.000")    # 10/30 * 9
    # a value from before the month carries in until the first row
    assert storage_gb_months({"2026-11-16": 0}, "2026-11", before=3 * 10**9) == Decimal("1.500")    # 15/30 * 3
    assert storage_gb_months({}, "2026-02", before=10**9 // 3) == Decimal("0.333")                   # rounded


# ------------------------------------------------------------------ the close
def test_closing_a_period_freezes_seats_storage_and_tokens_and_a_second_close_changes_nothing(c):
    from giodat.domain import AuditEvent
    c.identity.resolve(ALICE)
    c.identity.resolve(BOB)
    upload(c, ALICE, "a.txt", b"metered bytes")
    drain(c)
    day = c.usage.today()
    period = day.strftime("%Y-%m")
    c.repo.add_audit(AuditEvent(tenant_id="acme", actor_id="alice", action="ask", created_at=time.time(),
                                details={"tokens": 12, "input_tokens": 10, "output_tokens": 2, "model": "m1"}))
    c.usage.rollup()
    assert c.billing.close(period) >= 1
    frozen = c.billing.period("acme", period)
    assert frozen["closed"] is True
    assert frozen["seats"] == 1 and frozen["seat_list"] == ["alice"]
    assert frozen["ai_tokens"] == {"m1": {"input": 10, "output": 2}}
    assert Decimal(frozen["storage_gb_months"]) >= 0
    # what happens afterwards never changes a closed period
    c.search.search(BOB, "late")
    c.repo.add_audit(AuditEvent(tenant_id="acme", actor_id="bob", action="ask", created_at=time.time(),
                                details={"tokens": 99, "input_tokens": 90, "output_tokens": 9, "model": "m1"}))
    c.usage.rollup()
    assert c.billing.close(period) == 0
    assert c.billing.period("acme", period) == frozen


def test_an_open_period_shows_its_meters_so_far(c):
    c.identity.resolve(ALICE)
    c.search.search(ALICE, "so far")
    c.usage.rollup()
    now = c.billing.period("acme", c.usage.today().strftime("%Y-%m"))
    assert now["closed"] is False and now["seat_list"] == ["alice"]


def test_the_previous_period_closes_only_three_days_after_it_ends(c):
    c.identity.resolve(ALICE)
    c.billing.first_period = "2026-01"
    clock = {"now": ts("2026-12-03", 23)}
    c.billing.clock = lambda: clock["now"]
    assert c.billing.close_due() == 0                         # 3 Dec: November still open (late rollups)
    assert c.billing.period("acme", "2026-11")["closed"] is False
    clock["now"] = ts("2026-12-04", 0)
    assert c.billing.close_due() >= 1                         # 4 Dec 00:00 UTC: November closes
    assert c.billing.period("acme", "2026-11")["closed"] is True
    assert c.billing.close_due() == 0                         # once


def test_a_period_is_a_calendar_month_written_yyyy_mm(c):
    from giodat.domain import ValidationError
    for bad in ("2026-13", "2026-1", "26-11", "2026-11-01", "", "../x"):
        with pytest.raises(ValidationError):
            c.billing.period("acme", bad)


def test_nothing_closes_before_the_first_billed_period_and_without_one_billing_is_off(c):
    # the first billed period is the first full month after release (DESIGN_LOG 53): earlier months never close
    c.identity.resolve(ALICE)
    c.billing.clock = lambda: ts("2026-12-10")
    c.billing.first_period = ""
    assert c.billing.close_due() == 0                       # billing off: nothing closes
    c.billing.first_period = "2026-12"
    assert c.billing.close_due() == 0                       # November is before the first billed period
    assert c.billing.period("acme", "2026-11")["closed"] is False
    c.billing.first_period = "2026-11"
    assert c.billing.close_due() >= 1
