"""Billing (ADR 53): the close freezes each tenant's meters for a billing period. Through the services and
ports, on the real Postgres repository (the `c` fixture)."""
import time
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from helpers import drain, upload
from psycopg.errors import InsufficientPrivilege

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
    assert storage_gb_months(days, "2026-11") == Decimal("5.000")


def test_a_day_without_a_snapshot_counts_zero():
    # never an estimate that could overbill (ADR 62): days before the tenant existed, and days no rollup recorded
    assert storage_gb_months({"2026-11-21": 9 * 10**9}, "2026-11") == Decimal("0.300")               # 1/30 * 9
    assert storage_gb_months({"2026-11-01": 3 * 10**9, "2026-11-03": 3 * 10**9}, "2026-11") == Decimal("0.200")
    assert storage_gb_months({"2026-02-01": 10**9 // 3 * 28}, "2026-02") == Decimal("0.333")          # rounded


def test_storage_is_rounded_down_never_up():
    # never billed above what was held, rounding included (ADR 62): 0.0005 and 0.0019 GB-months
    assert storage_gb_months({"2026-11-01": 15 * 10**6}, "2026-11") == Decimal("0.000")
    assert storage_gb_months({"2026-11-01": 57 * 10**6}, "2026-11") == Decimal("0.001")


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


def test_the_close_never_freezes_a_snapshot_above_what_the_day_held(c):
    # a day's last hourly snapshot, never re-rolled (housekeeping down from that evening past the next day), can hold
    # bytes the day didn't hold at its end (deleted that night; here: arrived later): the close lowers it first
    from giodat.domain import Tenant
    c.repo.create_tenant(Tenant("acme", quota_bytes=10**12, created_at=0))
    c.identity.resolve(ALICE)
    upload(c, ALICE, "a.txt", b"x" * 10**6)
    for d in range(1, 32):   # each evening's run: live bytes (they arrived later, in fact), 0.001 GB-months
        c.repo.rollup_usage(date(2026, 1, d), snapshot=True)
    assert c.repo.list_usage("acme", "2026-01-15", "2026-01-15")[0].storage_bytes == 10**6
    c.billing.close("2026-01")
    assert c.billing.period("acme", "2026-01")["storage_gb_months"] == "0.000"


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


def test_months_whose_close_was_missed_close_later_oldest_first(c):
    # housekeeping down from 4 December to 9 February: November was never closed on time; neither month is lost
    c.identity.resolve(ALICE)                                              # acme exists from November
    c.billing.first_period = "2026-11"
    c.billing.clock = lambda: ts("2027-02-09", 12)
    assert c.billing.close_due() == 3                                      # November, December, January
    assert all(c.billing.period("acme", p)["closed"] for p in ("2026-11", "2026-12", "2027-01"))
    assert c.billing.period("acme", "2026-10")["closed"] is False         # before the first billed period
    assert c.billing.close_due() == 0


def test_a_period_is_a_calendar_month_written_yyyy_mm(c):
    from giodat.domain import ValidationError
    for bad in ("2026-13", "2026-1", "26-11", "2026-11-01", "", "../x"):
        with pytest.raises(ValidationError):
            c.billing.period("acme", bad)


def test_nothing_closes_before_the_first_billed_period_and_without_one_billing_is_off(c):
    # the first billed period is the first full month after release (ADR 53): earlier months never close
    c.identity.resolve(ALICE)
    c.billing.clock = lambda: ts("2026-12-10")
    c.billing.first_period = ""
    assert c.billing.close_due() == 0                       # billing off: nothing closes
    c.billing.first_period = "2026-12"
    assert c.billing.close_due() == 0                       # November is before the first billed period
    assert c.billing.period("acme", "2026-11")["closed"] is False
    c.billing.first_period = "2026-11"
    assert c.billing.close_due() >= 1


# ------------------------------------------------------------------ the purge placeholder
def test_a_purged_users_seats_become_an_erased_user_and_every_count_stays(c):
    # ADR 53: the list keeps its length, the count matches it, nothing identifies the person; and the daily
    # rollup (which recounts from the audit log, where they still act) must not bring the id back
    c.identity.resolve(ALICE)
    c.identity.resolve(BOB)
    c.search.search(ALICE, "a")
    c.search.search(BOB, "b")
    c.usage.rollup()
    period = c.usage.today().strftime("%Y-%m")
    c.billing.first_period = period
    c.billing.close(period)                                  # a closed list with bob in it
    c.admin.purge_user("bob")
    from helpers import drain
    drain(c)                                                 # the purge job runs to the end
    c.usage.rollup()
    closed = c.billing.period("acme", period)
    assert closed["seats"] == 2 and len(closed["seat_list"]) == 2
    assert "bob" not in closed["seat_list"] and "alice" in closed["seat_list"]
    assert [s for s in closed["seat_list"] if s.startswith("an erased user (purged on ")] != []
    # the open view of the same period (another tenant's view of "so far" uses the rollup set): no id either
    assert "bob" not in c.usage.seats("acme", period) and len(c.usage.seats("acme", period)) == 2



def test_a_user_purged_before_the_rollup_still_has_their_seat_as_an_erased_user_and_only_once(c):
    # they acted, then their purge finished within the hour, before the rollup counted the day: the seat must still
    # count (as the placeholder), and every later rollup of that day must neither add a second one nor bring the id back
    c.identity.resolve(ALICE)
    c.identity.resolve(BOB)
    c.search.search(ALICE, "a")
    c.search.search(BOB, "b")
    c.admin.clock = lambda: 1_700_000_000.0                  # 2023-11-14 (UTC): the erase date comes from the clock
    c.admin.purge_user("bob")
    from helpers import drain
    drain(c)
    period = c.usage.today().strftime("%Y-%m")
    for _ in range(2):
        c.usage.rollup()
        assert sorted(c.usage.seats("acme", period)) == ["alice", "an erased user (purged on 2023-11-14)"]


# ------------------------------------------------------------------ adjustments
def test_operators_record_adjustments_with_a_reason_and_tenant_admins_only_see_them(c):
    from giodat.domain import Forbidden, ValidationError
    from giodat.identity import Identity  # noqa: F401
    OPS = User(user_id="ops", tenant_id="staff", roles=("platform_admin",))
    c.identity.resolve(ALICE)
    c.search.search(ALICE, "a")
    c.usage.rollup()
    period = c.usage.today().strftime("%Y-%m")
    c.billing.first_period = period
    ops, admin = c.identity.resolve(OPS), c.identity.resolve(ALICE)
    with pytest.raises(ValidationError):                     # only closed periods are adjusted
        c.billing.add_adjustment(ops, "acme", period, "seats", "-1", "goodwill")
    c.billing.close(period)
    adj = c.billing.add_adjustment(ops, "acme", period, "seats", "-1", "a duplicate account")
    assert adj["amount"] == "-1.000" and adj["reason"] == "a duplicate account"
    for meter, amount, reason in (("seats", "-1", ""), ("seatz", "1", "x"), ("seats", "abc", "x"),
                                  ("seats", "0", "x"), ("ai_input:", "5", "x")):
        with pytest.raises(ValidationError):
            c.billing.add_adjustment(ops, "acme", period, meter, amount, reason)
    with pytest.raises(Forbidden):                           # a tenant admin may not correct their own bill
        c.billing.add_adjustment(admin, "acme", period, "seats", "-5", "please")
    shown = c.billing.period("acme", period)
    assert shown["seats"] == 1 and [a["meter"] for a in shown["adjustments"]] == ["seats"]   # frozen numbers kept
    assert c.audit.query(admin, action="billing.adjustment")["events"]                          # audited, in acme


def test_closed_periods_and_their_adjustments_go_after_the_retention(c):
    c.identity.resolve(ALICE)
    c.usage.rollup()
    period = c.usage.today().strftime("%Y-%m")
    c.billing.close(period)
    c.billing.retention_s = 10 * 365.25 * 86400
    assert c.billing.purge_old() == 0                        # within the retention: kept
    later = c.billing.clock() + 11 * 365.25 * 86400
    c.billing.clock = lambda: later
    assert c.billing.purge_old() >= 1
    assert c.billing.period("acme", period)["closed"] is False   # gone (the open view recomputes nothing old)


# ------------------------------------------------------------------ the push (rows as the queue)
def closed_with_tokens(c):
    from giodat.domain import AuditEvent
    c.identity.resolve(ALICE)
    c.repo.add_audit(AuditEvent(tenant_id="acme", actor_id="alice", action="ask", created_at=time.time(),
                                details={"tokens": 12, "input_tokens": 10, "output_tokens": 2, "model": "m1"}))
    c.usage.rollup()
    period = c.usage.today().strftime("%Y-%m")
    c.billing.close(period)
    return period


def test_a_closed_period_is_pushed_once_per_meter_and_only_for_a_linked_tenant(c):
    from giodat.adapters.memory import MemoryBillingProvider
    provider = MemoryBillingProvider()
    c.billing.provider = provider
    period = closed_with_tokens(c)
    assert c.billing.push_due() == 0 and provider.reports == []        # no customer id yet: metered, not pushed
    OPS = User(user_id="ops", tenant_id="staff", roles=("platform_admin",))
    c.platform_admin.update_tenant(c.identity.resolve(OPS), "acme", {"billing_customer_id": "cus_123"})
    assert c.billing.push_due() == 1
    sent = {(r["meter"], r["quantity"]) for r in provider.reports}
    assert sent == {("seats", "1"), ("storage", c.billing.period("acme", period)["storage_gb_months"]),
                    ("ai_input:m1", "10"), ("ai_output:m1", "2")}
    assert {r["customer_id"] for r in provider.reports} == {"cus_123"}
    assert {r["idempotency_key"] for r in provider.reports} == {f"acme:{period}:{m}" for m, _ in sent}
    assert c.billing.period("acme", period)["pushed"] is True
    assert c.billing.push_due() == 0 and len(provider.reports) == 4    # once


def test_a_push_that_fails_is_retried_on_the_next_run_and_never_marked(c):
    from giodat.adapters.memory import MemoryBillingProvider
    provider = MemoryBillingProvider()
    c.billing.provider = provider
    period = closed_with_tokens(c)
    c.repo.update_tenant("acme", billing_customer_id="cus_123")
    provider.down = True
    assert c.billing.push_due() == 0                                   # failed: logged, counted, left unpushed
    assert c.billing.period("acme", period)["pushed"] is False
    provider.down = False
    assert c.billing.push_due() == 1 and c.billing.period("acme", period)["pushed"] is True
    keys = [r["idempotency_key"] for r in provider.reports]
    assert len(keys) == len(set(keys))                                 # the provider ignores repeats by key


def test_tenant_admins_cant_link_their_tenant_to_a_billing_customer(c):
    # only operators (the platform's tenant update): a tenant admin has no tenant update at all, and this one refuses
    from giodat.domain import Forbidden
    with pytest.raises(Forbidden):
        c.platform_admin.update_tenant(c.identity.resolve(ALICE), "acme", {"billing_customer_id": "cus_mine"})


# ------------------------------------------------------------------ who sees what (ADR 53, Q10/Q23)
OPS = User(user_id="ops", tenant_id="staff", roles=("platform_admin",))


def test_a_tenant_admin_sees_their_own_tenants_billing_and_nobody_elses(c):
    from giodat.domain import Forbidden
    period = closed_with_tokens(c)
    admin, bob = c.identity.resolve(ALICE), c.identity.resolve(BOB)
    view = c.billing.tenant_view(admin, period)
    assert view["tenant_id"] == "acme" and view["period"]["closed"] is True
    assert [p["period"] for p in view["closed_periods"]] == [period]
    assert "billing_customer_id" not in view                         # the provider's side is the operators'
    assert c.billing.tenant_view(admin, None)["period"]["period"] == c.usage.today().strftime("%Y-%m")
    with pytest.raises(Forbidden):
        c.billing.tenant_view(bob, period)                           # not a tenant admin


def test_a_tenant_admin_sees_no_billing_link_sent_status_or_operator_ids(c):
    # ADR 53: tenant admins see quantities, seats and adjustments; the provider's side is the operators'
    period = closed_with_tokens(c)
    ops, admin = c.identity.resolve(OPS), c.identity.resolve(ALICE)
    c.platform_admin.update_tenant(ops, "acme", {"billing_customer_id": "cus_hidden"})
    c.billing.add_adjustment(ops, "acme", period, "seats", "-1", "duplicate account")
    assert "billing_customer_id" not in c.tenant_admin.overview(admin)["tenant"]
    assert c.platform_admin.get_tenant(ops, "acme")["tenant"]["billing_customer_id"] == "cus_hidden"
    view = c.billing.tenant_view(admin, period)
    assert "pushed" not in view["period"] and all("pushed" not in p for p in view["closed_periods"])
    (adj,) = view["period"]["adjustments"]
    assert adj["reason"] == "duplicate account" and "actor_id" not in adj
    full = c.billing.operator_view(ops, "acme", period)
    assert "pushed" in full["period"] and full["period"]["adjustments"][0]["actor_id"] == "platform:ops"


def test_operators_see_every_tenant_and_each_periods_close_and_push(c):
    from giodat.domain import Forbidden, NotFound
    period = closed_with_tokens(c)
    ops = c.identity.resolve(OPS)
    c.platform_admin.update_tenant(ops, "acme", {"billing_customer_id": "cus_9"})
    one = c.billing.operator_view(ops, "acme", period)
    assert one["billing_customer_id"] == "cus_9" and one["period"]["closed"] is True
    rows = c.billing.overview(ops, period)["tenants"]
    acme = next(r for r in rows if r["tenant_id"] == "acme")
    assert acme["seats"] == 1 and acme["pushed"] is False and acme["linked"] is True
    with pytest.raises(NotFound):
        c.billing.operator_view(ops, "no-such-tenant", period)
    with pytest.raises(Forbidden):
        c.billing.overview(c.identity.resolve(ALICE), period)        # a tenant admin is no operator


def test_the_operator_overview_lists_tenants_not_closed_yet_too(c):
    period = closed_with_tokens(c)                                         # acme closed
    c.identity.resolve(User(user_id="zed", tenant_id="newco"))             # a tenant the close didn't see
    rows = {r["tenant_id"]: r for r in c.billing.overview(c.identity.resolve(OPS), period)["tenants"]}
    assert rows["acme"]["closed"] is True and rows["acme"]["seats"] == 1
    assert rows["newco"] == {"tenant_id": "newco", "period": period, "closed": False, "linked": False}


def test_operators_download_a_period_as_csv_meters_and_adjustments_and_text_cant_become_a_formula(c):
    import csv
    import io

    from giodat.domain import Forbidden
    period = closed_with_tokens(c)
    ops = c.identity.resolve(OPS)
    c.platform_admin.update_tenant(ops, "acme", {"billing_customer_id": "cus_7"})
    c.billing.add_adjustment(ops, "acme", period, "seats", "-1", "=HYPERLINK(\"http://evil\")")
    out = c.billing.export(ops, period)
    rows = list(csv.DictReader(io.StringIO(out["csv"])))
    frozen = {(r["meter"], r["quantity"]) for r in rows if r["kind"] == "meter"}
    assert {("seats", "1"), ("ai_input:m1", "10"), ("ai_output:m1", "2")} <= frozen
    assert {r["billing_customer_id"] for r in rows} == {"cus_7"}
    (adj,) = [r for r in rows if r["kind"] == "adjustment"]
    assert adj["quantity"] == "-1.000" and adj["reason"].startswith("'=")   # shown as text, never run
    with pytest.raises(Forbidden):
        c.billing.export(c.identity.resolve(ALICE), period)


def test_a_user_purged_before_migration_019_never_comes_back_by_id(c):
    # their purge (or one still running) left no erased seat: their seats already became 018's placeholders, so the
    # rollup must not count them by id again (the user's choice: skip them, 2026-11-12)
    c.identity.resolve(ALICE)
    c.identity.resolve(BOB)
    c.search.search(ALICE, "a")
    c.search.search(BOB, "b")
    c.admin.purge_user("bob")                                # requested; the job hasn't finished: no erased seat
    c.usage.rollup()
    assert "bob" not in c.usage.seats("acme", c.usage.today().strftime("%Y-%m"))


def test_a_month_retention_removed_is_never_closed_again(c):
    # after a restart close_due walks from BILLING_FIRST_PERIOD again: a month whose closed record retention removed
    # must stay gone, not be re-closed from rollups that may be gone too and pushed a second time
    c.identity.resolve(ALICE)
    clock = {"now": ts("2026-12-05", 0)}
    c.billing.clock = lambda: clock["now"]
    c.billing.first_period = "2026-11"
    c.billing.retention_s = 365 * 86400
    assert c.billing.close_due() == 1                                     # November
    clock["now"] = ts("2028-03-01", 0)
    assert c.billing.purge_old() == 1
    c.billing._closed.clear()                                              # a restart
    c.billing.close_due()
    assert c.billing.period("acme", "2026-11")["closed"] is False
    assert c.billing.period("acme", "2027-12")["closed"] is True          # within retention: closed


def test_a_billing_download_is_audited_and_refused_without_its_audit_entry(c):
    period = closed_with_tokens(c)
    ops = c.identity.resolve(OPS)
    c.billing.export(ops, period)
    (event,) = c.audit.query(c.identity.resolve(User(user_id="ops", tenant_id="staff",
                                                     roles=("platform_admin", "tenant_admin"))),
                             action="billing.export")["events"]
    assert event["details"]["period"] == period

    def broken(event):
        raise RuntimeError("audit db down")
    c.repo.add_audit = broken
    with pytest.raises(RuntimeError):
        c.billing.export(ops, period)


def test_an_adjustment_without_its_audit_event_is_not_recorded(c, audit_refused):
    period = closed_with_tokens(c)
    ops = c.identity.resolve(OPS)
    with audit_refused(), pytest.raises(InsufficientPrivilege):
        c.billing.add_adjustment(ops, "acme", period, "seats", "-1", "goodwill")
    assert c.repo.list_adjustments("acme", period) == []


def test_a_tenant_admins_billing_view_is_built_from_what_they_may_see(c):
    # an allow-list: a field added for operators later stays theirs unless added here on purpose
    period = closed_with_tokens(c)
    view = c.billing.tenant_view(c.identity.resolve(ALICE), period)
    assert set(view) == {"tenant_id", "period", "closed_periods"}
    assert set(view["period"]) == {"period", "closed", "closed_at", "seats", "seat_list", "storage_gb_months",
                                   "ai_tokens", "adjustments"}
    assert all(set(p) == {"period", "closed", "closed_at", "seats", "storage_gb_months", "ai_tokens"}
               for p in view["closed_periods"])
