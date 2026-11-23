"""Tenant-admin / platform-operator services and daily usage rollups."""
import time
from datetime import date, timedelta

import pytest
from helpers import drain, upload

from giodat.domain import AccountStatus, Forbidden, NotFound, TenantStatus, User, ValidationError, day_bounds
from giodat.usage import UsageService

ADMIN = User("root", "acme", email="root@acme.com", roles=("tenant_admin",))
ALICE = User("alice", "acme", email="alice@acme.com", name="Alice")
BOB = User("bob", "acme", email="bob@acme.com", name="Bob")
EVE = User("eve", "evilcorp", email="eve@evil.com")
OPS = User("ops1", "platform", roles=("platform_admin",))


def idents(c):
    return {u.user_id: c.identity.resolve(u) for u in (ADMIN, ALICE, BOB, EVE, OPS)}


# ================================================================== tenant admin
def test_tenant_admin_requires_role(c):
    i = idents(c)
    for call in (lambda: c.tenant_admin.overview(i["alice"]),
                 lambda: c.tenant_admin.list_users(i["alice"]),
                 lambda: c.tenant_admin.usage(i["alice"])):
        with pytest.raises(Forbidden):
            call()


def test_overview_and_user_listing_scoped_to_tenant(c):
    i = idents(c)
    upload(c, ALICE, "a.txt", b"hello admin world")
    ov = c.tenant_admin.overview(i["root"])
    assert ov["tenant"]["tenant_id"] == "acme" and ov["stats"]["files"] == 1
    assert ov["stats"]["users_active"] == 3 and ov["tenant"]["used_bytes"] == len(b"hello admin world")
    users = c.tenant_admin.list_users(i["root"])["users"]
    assert [u["user_id"] for u in users] == ["alice", "bob", "root"]  # no eve, sorted
    assert [u["user_id"] for u in c.tenant_admin.list_users(i["root"], q="ALI")["users"]] == ["alice"]


def test_user_listing_pagination(c):
    i = idents(c)
    for n in range(5):
        c.identity.resolve(User(f"u{n}", "acme"))
    p1 = c.tenant_admin.list_users(i["root"], limit=3)
    p2 = c.tenant_admin.list_users(i["root"], limit=3, cursor=p1["next_cursor"])
    p3 = c.tenant_admin.list_users(i["root"], limit=3, cursor=p2["next_cursor"])
    all_ids = [u["user_id"] for p in (p1, p2, p3) for u in p["users"]]
    assert all_ids == sorted(all_ids) and len(all_ids) == 8 and p3["next_cursor"] is None
    with pytest.raises(ValidationError):
        c.tenant_admin.list_users(i["root"], cursor="!!")


def test_deactivate_activate_and_guards(c):
    i = idents(c)
    c.tenant_admin.set_user_status(i["root"], "bob", AccountStatus.DEACTIVATED)
    with pytest.raises(Forbidden):
        c.identity.resolve(BOB)
    assert c.tenant_admin.list_users(i["root"], status="deactivated")["users"][0]["user_id"] == "bob"
    c.tenant_admin.set_user_status(i["root"], "bob", AccountStatus.ACTIVE)
    assert c.identity.resolve(BOB)
    with pytest.raises(NotFound):  # other tenant's users are invisible
        c.tenant_admin.set_user_status(i["root"], "eve", AccountStatus.DEACTIVATED)
    with pytest.raises(ValidationError):
        c.tenant_admin.set_user_status(i["root"], "root", AccountStatus.DEACTIVATED)


def test_purge_requires_typed_confirmation_and_is_audited(c):
    i = idents(c)
    fid = upload(c, BOB, "b.txt", b"bob data to purge")["file_id"]
    drain(c)
    with pytest.raises(ValidationError):
        c.tenant_admin.purge_user(i["root"], "bob", confirm="yes")
    out = c.tenant_admin.purge_user(i["root"], "bob", confirm="bob")
    assert out == {"user_id": "bob", "status": "purging"}
    drain(c)
    assert c.repo.get(fid).deleted
    events = c.audit.query(c.identity.resolve(ADMIN), actor_id="root")["events"]
    assert {"admin.user_purge", "admin.user_deactivated", "admin.user_purge_done"} <= {e["action"] for e in events}


# ================================================================== platform admin
def test_platform_requires_role(c):
    i = idents(c)
    with pytest.raises(Forbidden):
        c.platform_admin.list_tenants(i["root"])  # tenant admin is not a platform admin


def test_platform_lists_and_updates_tenants(c):
    i = idents(c)
    names = [t["tenant_id"] for t in c.platform_admin.list_tenants(i["ops1"])["tenants"]]
    assert names == ["acme", "evilcorp", "platform"]
    assert [t["tenant_id"] for t in c.platform_admin.list_tenants(i["ops1"], q="evil")["tenants"]] == ["evilcorp"]
    out = c.platform_admin.update_tenant(i["ops1"], "acme", {"plan": "pro", "quota_bytes": 10**9,
                                                             "rate_multiplier": 5, "keep_versions": 3})
    t = out["tenant"]
    assert (t["plan"], t["quota_bytes"], t["rate_multiplier"], t["keep_versions"]) == ("pro", 10**9, 5, 3)
    with pytest.raises(ValidationError):
        c.platform_admin.update_tenant(i["ops1"], "acme", {"used_bytes": 0})  # not editable
    with pytest.raises(NotFound):
        c.platform_admin.get_tenant(i["ops1"], "ghost")


def test_platform_suspend_is_audited_in_target_tenant(c):
    i = idents(c)
    c.platform_admin.set_status(i["ops1"], "acme", TenantStatus.SUSPENDED)
    c.identity.invalidate()
    with pytest.raises(Forbidden):
        c.identity.resolve(ALICE)
    ev = c.repo.list_audit("acme", limit=1)[0]
    assert ev.action == "admin.tenant_suspended" and ev.actor_id == "platform:ops1"
    with pytest.raises(ValidationError):
        c.platform_admin.set_status(i["ops1"], "platform", TenantStatus.SUSPENDED)


# ================================================================== usage
def test_rollup_counts_and_snapshots(c):
    idents(c)
    upload(c, ALICE, "a.txt", b"usage counting text alpha")
    upload(c, BOB, "b.txt", b"usage counting text beta")
    drain(c)
    c.search.search(ALICE, "usage")
    c.search.search(BOB, "counting")
    c.ask.ask(ALICE, "what is counted?")
    c.uploads.download_url(ALICE, c.repo.files_owned_by("alice")[0].file_id)
    assert c.housekeeper.run_once()["usage_rows"] > 0

    s = c.usage.series("acme", days=7)
    today = s["points"][-1]
    assert (today["uploads"], today["searches"], today["asks"], today["downloads"]) == (2, 2, 1, 1)
    assert today["files"] == 2 and today["users"] == 3
    assert today["storage_bytes"] == c.repo.reserved_bytes("acme")
    assert s["totals"]["uploads"] == 2 and len(s["points"]) == 7
    assert all(p["uploads"] == 0 for p in s["points"][:-1])  # zero-filled history


def test_rollup_is_idempotent_and_platform_sums(c):
    idents(c)
    upload(c, ALICE, "a.txt", b"one")
    upload(c, EVE, "e.txt", b"two")
    c.usage.rollup()
    c.usage.rollup()
    acme = c.usage.series("acme", 1)["points"][0]
    allt = c.usage.series(None, 1)["points"][0]
    assert acme["uploads"] == 1 and allt["uploads"] == 2  # not doubled by re-runs


@pytest.mark.memory_only  # inspects MemoryRepo internals
def test_snapshots_carry_forward_and_counters_dont():
    from giodat.adapters.memory import MemoryRepo
    from giodat.domain import AuditEvent, Tenant
    repo = MemoryRepo()
    repo.create_tenant(Tenant("acme", quota_bytes=100, created_at=0))
    d0 = date(2026, 10, 1)
    clock = [day_bounds(d0)[0] + 3600]
    svc = UsageService(repo, clock=lambda: clock[0])
    repo.tenants["acme"].used_bytes = 42
    repo.add_audit(AuditEvent("acme", "alice", "search", created_at=clock[0]))
    svc.rollup()
    clock[0] += 3 * 86400  # three days later, no activity, no rollups in between
    s = svc.series("acme", days=4)
    assert [p["storage_bytes"] for p in s["points"]] == [42, 42, 42, 42]  # gauge carried forward
    assert [p["searches"] for p in s["points"]] == [1, 0, 0, 0]


def test_a_day_no_run_recorded_gets_zero_storage_from_the_reroll(c):
    # a UTC day without a housekeeping run gets its row from the next day's re-roll of yesterday: storage, which is
    # billed, is 0 rather than an estimate that could overbill (ADR 62); the counts aren't billed and are live
    idents(c)
    upload(c, ALICE, "a.txt", b"held, but nobody recorded it that day")
    day = c.usage.today()
    c.repo.rollup_usage(day, snapshot=False)
    row = c.repo.list_usage("acme", day.isoformat(), day.isoformat())[0]
    assert row.storage_bytes == 0
    assert (row.files, row.versions, row.users) == (1, 1, 3)


def test_the_next_days_rollup_lowers_storage_deleted_after_the_snapshot(c):
    # the day's snapshot is its last hourly run; what was deleted after it isn't billed for that day (ADR 62)
    idents(c)
    upload(c, ALICE, "a.txt", b"kept")
    gone = upload(c, ALICE, "b.txt", b"deleted after the snapshot")["file_id"]
    day = c.usage.today()
    c.repo.rollup_usage(day, snapshot=True)
    c.uploads.delete(ALICE, gone)
    c.usage.clock = lambda: time.time() + 86400   # the next day's run
    c.usage.rollup()
    row = c.repo.list_usage("acme", day.isoformat(), day.isoformat())[0]
    assert row.storage_bytes == len(b"kept")
    assert row.files == 2  # not billed: the row keeps the snapshot's counts


def test_settling_counts_only_bytes_that_had_arrived_by_the_days_end(c):
    # a reservation isn't bytes held: an upload still pending, or one whose bytes arrived after the day ended, isn't
    # billed for the day (ADR 62)
    from giodat.domain import FileStatus
    idents(c)
    arrived = upload(c, ALICE, "a.txt", b"arrived")["file_id"]
    upload(c, ALICE, "p.txt", b"never finished", complete=False)
    late = upload(c, ALICE, "l.txt", b"arrives tomorrow", verify=False)["file_id"]
    day = c.usage.today()
    c.repo.rollup_usage(day, snapshot=True)   # used_bytes: all three reservations
    clock = c.finalizer.clock
    c.finalizer.clock = lambda: clock() + 86400
    c.finalizer.finalize(late)
    # touched after the day (a reconciler re-send moves updated_at): its bytes had still arrived in time
    c.repo.transition(arrived, [FileStatus.UPLOADED], FileStatus.UPLOADED, version=1, updated_at=clock() + 86400)
    c.repo.settle_storage(day, day)
    row = c.repo.list_usage("acme", day.isoformat(), day.isoformat())[0]
    assert row.storage_bytes == len(b"arrived")


def test_bytes_deleted_after_a_day_are_still_billed_for_it(c):
    # what a day held at its end: deleting later (before the close, say) doesn't erase the days it was kept
    from giodat.domain import FileStatus, Tenant
    c.repo.create_tenant(Tenant("acme", quota_bytes=10**9, created_at=0))
    idents(c)
    yesterday = c.usage.today() - timedelta(days=1)
    clock = c.finalizer.clock
    c.finalizer.clock = lambda: clock() - 86400   # their bytes arrived yesterday
    deleted = upload(c, ALICE, "d.txt", b"file deleted today")["file_id"]
    failed = upload(c, ALICE, "f.txt", b"version ended today")["file_id"]
    c.repo.rollup_usage(yesterday, snapshot=True)
    c.uploads.delete(ALICE, deleted)
    c.repo.transition(failed, [FileStatus.UPLOADED], FileStatus.FAILED, version=1, updated_at=time.time())
    c.repo.settle_storage(yesterday, yesterday)
    row = c.repo.list_usage("acme", yesterday.isoformat(), yesterday.isoformat())[0]
    assert row.storage_bytes == len(b"file deleted today") + len(b"version ended today")


def test_deleting_a_file_keeps_the_end_of_a_version_that_ended_before(c):
    # a version that failed yesterday held nothing at yesterday's end, even if its file is only deleted today
    from giodat.domain import FileStatus, Tenant
    c.repo.create_tenant(Tenant("acme", quota_bytes=10**9, created_at=0))
    idents(c)
    yesterday = c.usage.today() - timedelta(days=1)
    clock = c.finalizer.clock
    c.finalizer.clock = lambda: clock() - 2 * 86400   # arrived the day before yesterday
    fid = upload(c, ALICE, "f.txt", b"failed yesterday")["file_id"]
    c.repo.rollup_usage(yesterday, snapshot=True)
    start, end = day_bounds(yesterday)
    c.repo.transition(fid, [FileStatus.UPLOADED], FileStatus.FAILED, version=1, updated_at=start + 60)
    c.uploads.delete(ALICE, fid)
    c.repo.settle_storage(yesterday, yesterday)
    assert c.repo.list_usage("acme", yesterday.isoformat(), yesterday.isoformat())[0].storage_bytes == 0


def _as_before_migration_020(c, file_id):
    # a version verified before uploaded_at existed (or by older code during the rollout): no arrival time
    if hasattr(c.repo, "uploaded_at"):
        for key in [k for k in c.repo.uploaded_at if k[0] == file_id]:
            del c.repo.uploaded_at[key]
    else:
        with c.repo.pool.connection() as conn:
            conn.execute("UPDATE file_versions SET uploaded_at = NULL WHERE file_id = %s", (file_id,))


def test_an_older_version_deleted_after_a_day_is_still_billed_for_it(c):
    # every version from before migration 020 has no uploaded_at: ending it must not erase the days it was kept
    from giodat.domain import FileStatus, Tenant
    c.repo.create_tenant(Tenant("acme", quota_bytes=10**9, created_at=0))
    idents(c)
    yesterday = c.usage.today() - timedelta(days=1)
    clock = c.finalizer.clock
    c.finalizer.clock = lambda: clock() - 86400
    deleted = upload(c, ALICE, "d.txt", b"old file deleted today")["file_id"]
    failed = upload(c, ALICE, "f.txt", b"old version ended today")["file_id"]
    for fid in (deleted, failed):
        _as_before_migration_020(c, fid)
    c.repo.rollup_usage(yesterday, snapshot=True)
    c.uploads.delete(ALICE, deleted)
    c.repo.transition(failed, [FileStatus.UPLOADED], FileStatus.FAILED, version=1, updated_at=time.time())
    c.repo.settle_storage(yesterday, yesterday)
    row = c.repo.list_usage("acme", yesterday.isoformat(), yesterday.isoformat())[0]
    assert row.storage_bytes == len(b"old file deleted today") + len(b"old version ended today")


def test_settling_never_raises_a_days_storage(c):
    # bytes that came after the day's last snapshot stay out: settling only ever lowers (ADR 62)
    idents(c)
    upload(c, ALICE, "a.txt", b"in the snapshot")
    day = c.usage.today()
    c.repo.rollup_usage(day, snapshot=True)
    upload(c, ALICE, "b.txt", b"after the last run, before midnight")
    c.repo.settle_storage(day, day)
    assert c.repo.list_usage("acme", day.isoformat(), day.isoformat())[0].storage_bytes == len(b"in the snapshot")


def test_settling_several_days_at_once_gives_each_day_what_it_held_at_its_end(c):
    # the close settles a whole month in one go; arrivals and ends exactly on a midnight belong to the next day
    from giodat.domain import FileStatus, Tenant
    c.repo.create_tenant(Tenant("acme", quota_bytes=10**9, created_at=0))
    idents(c)
    d1 = c.usage.today() - timedelta(days=5)
    days = [d1 + timedelta(days=n) for n in range(4)]
    clock = c.finalizer.clock

    def arriving_at(t, name, data):
        c.finalizer.clock = lambda: t
        return upload(c, ALICE, name, data)["file_id"]

    arriving_at(day_bounds(d1)[0] - 3600, "a.txt", b"kept all along")
    ended = arriving_at(day_bounds(days[1])[0] + 60, "b.txt", b"arrives on day 2, ends at midnight")
    arriving_at(day_bounds(days[2])[0], "c.txt", b"arrives at midnight, day 3")
    c.finalizer.clock = clock
    for d in days:
        c.repo.rollup_usage(d, snapshot=True)   # every row: all three
    c.repo.transition(ended, [FileStatus.UPLOADED], FileStatus.FAILED, version=1, updated_at=day_bounds(days[1])[1])
    c.repo.settle_storage(days[0], days[-1])
    rows = c.repo.list_usage("acme", days[0].isoformat(), days[-1].isoformat())
    kept, ends = len(b"kept all along"), len(b"arrives on day 2, ends at midnight")
    late = len(b"arrives at midnight, day 3")
    assert [r.storage_bytes for r in rows] == [kept, kept + ends, kept + late, kept + late]


def test_a_version_whose_end_is_stamped_before_its_arrival_is_never_counted(c):
    # hosts' clocks apart: the end can be stamped before the arrival; it held nothing on any day, and taking it off
    # must not lower the days before it arrived either
    from giodat.domain import FileStatus, Tenant
    c.repo.create_tenant(Tenant("acme", quota_bytes=10**9, created_at=0))
    idents(c)
    days = [c.usage.today() - timedelta(days=n) for n in (4, 3, 2)]
    clock = c.finalizer.clock
    c.finalizer.clock = lambda: day_bounds(days[0])[0] - 3600
    upload(c, ALICE, "a.txt", b"kept all along")
    c.finalizer.clock = lambda: day_bounds(days[1])[0] + 60
    skewed = upload(c, ALICE, "s.txt", b"ended a day before it arrived")["file_id"]
    c.finalizer.clock = clock
    for d in days:
        c.repo.rollup_usage(d, snapshot=True)
    c.repo.transition(skewed, [FileStatus.UPLOADED], FileStatus.FAILED, version=1,
                      updated_at=day_bounds(days[0])[0] + 60)
    c.repo.settle_storage(days[0], days[-1])
    rows = c.repo.list_usage("acme", days[0].isoformat(), days[-1].isoformat())
    assert [r.storage_bytes for r in rows] == [len(b"kept all along")] * 3


def test_an_upload_whose_bytes_never_came_takes_nothing_off_when_it_ends(c):
    # a pending upload that expires has an end but no arrival: it never added its size, so it mustn't subtract it
    from giodat.domain import FileStatus, Tenant
    c.repo.create_tenant(Tenant("acme", quota_bytes=10**9, created_at=0))
    idents(c)
    yesterday = c.usage.today() - timedelta(days=1)
    clock = c.finalizer.clock
    c.finalizer.clock = lambda: clock() - 2 * 86400
    upload(c, ALICE, "a.txt", b"kept all along")
    c.finalizer.clock = clock
    pending = upload(c, ALICE, "p.txt", b"never finished, expired yesterday", complete=False)["file_id"]
    c.repo.rollup_usage(yesterday, snapshot=True)
    c.repo.transition(pending, [FileStatus.PENDING], FileStatus.EXPIRED, version=1,
                      updated_at=day_bounds(yesterday)[0] + 60)
    c.repo.settle_storage(yesterday, yesterday)
    row = c.repo.list_usage("acme", yesterday.isoformat(), yesterday.isoformat())[0]
    assert row.storage_bytes == len(b"kept all along")


def test_a_live_version_from_before_migration_020_is_still_billed(c):
    # no uploaded_at: a live version's updated_at stands for its arrival (never earlier than it)
    from giodat.domain import Tenant
    c.repo.create_tenant(Tenant("acme", quota_bytes=10**9, created_at=0))
    idents(c)
    yesterday = c.usage.today() - timedelta(days=1)
    clock = c.finalizer.clock
    c.finalizer.clock = lambda: clock() - 86400
    fid = upload(c, ALICE, "old.txt", b"verified before migration 020")["file_id"]
    c.finalizer.clock = clock
    _as_before_migration_020(c, fid)
    c.repo.rollup_usage(yesterday, snapshot=True)
    c.repo.settle_storage(yesterday, yesterday)
    row = c.repo.list_usage("acme", yesterday.isoformat(), yesterday.isoformat())[0]
    assert row.storage_bytes == len(b"verified before migration 020")


def test_live_counts_leave_out_deleted_files_dead_versions_and_deactivated_users(c):
    # one rule for "live", in the dashboard's stats and the usage snapshot alike
    from giodat.domain import FileStatus
    i = idents(c)
    upload(c, ALICE, "a.txt", b"live file")
    c.uploads.delete(ALICE, upload(c, ALICE, "d.txt", b"deleted file")["file_id"])
    failed = upload(c, ALICE, "f.txt", b"live file, its only version failed")["file_id"]
    c.repo.transition(failed, [FileStatus.UPLOADED], FileStatus.FAILED, version=1)
    c.tenant_admin.set_user_status(i["root"], "bob", AccountStatus.DEACTIVATED)
    stats = c.tenant_admin.overview(i["root"])["stats"]
    assert (stats["files"], stats["versions"], stats["users_active"], stats["users_deactivated"]) == (2, 1, 2, 1)
    day = c.usage.today()
    c.repo.rollup_usage(day, snapshot=True)
    row = c.repo.list_usage("acme", day.isoformat(), day.isoformat())[0]
    assert (row.files, row.versions, row.users) == (2, 1, 2)


def test_no_usage_row_for_a_day_before_the_tenant_existed(c):
    # ADR 53: those days count as zero; a row there would carry today's storage into a day (or month) it never had
    idents(c)
    upload(c, ALICE, "a.txt", b"created today")
    day_before = c.usage.today() - timedelta(days=1)
    assert c.repo.rollup_usage(day_before, snapshot=False) == 0
    assert c.repo.list_usage("acme", day_before.isoformat(), day_before.isoformat()) == []


def test_late_events_picked_up_by_rerolling_yesterday():
    from giodat.adapters.memory import MemoryRepo
    from giodat.domain import AuditEvent, Tenant
    repo = MemoryRepo()
    repo.create_tenant(Tenant("acme", quota_bytes=100, created_at=0))
    day1 = date(2026, 10, 1)
    clock = [day_bounds(day1)[1] - 60]  # 23:59 on day 1
    svc = UsageService(repo, clock=lambda: clock[0])
    svc.rollup()
    repo.add_audit(AuditEvent("acme", "a", "file.download", created_at=clock[0] + 30))  # 23:59:30
    clock[0] += 3600  # next day's first run re-rolls yesterday
    svc.rollup()
    assert svc.series("acme", 2)["points"][0]["downloads"] == 1


@pytest.mark.parametrize("days", [0, 401, "x"])
def test_series_validation(c, days):
    with pytest.raises(ValidationError):
        c.usage.series("acme", days)


def test_llm_tokens_counted(c):
    from giodat.ask import AskService
    from giodat.ports import LLMResult
    idents(c)
    upload(c, ALICE, "a.txt", b"tokens are counted per tenant")
    drain(c)

    class Paid:
        name = "paid"

        def answer(self, question, sources):
            return LLMResult(text="yes [1]", model="m", input_tokens=100, output_tokens=20)
    AskService(c.settings, c.search, Paid(), audit=c.audit).ask(ALICE, "are tokens counted?")
    c.usage.rollup()
    assert c.usage.series("acme", 1)["points"][0]["llm_tokens"] == 120


def test_both_repositories_count_audit_actions_by_the_one_rule(c):
    # domain.ACTION_COUNTERS is the only place that says which audit actions count;
    # the Postgres rollup gets its actions as parameters, the memory repo reads it directly
    from giodat.domain import ACTION_COUNTERS, COUNTERS, LLM_TOKENS_ACTION, AuditEvent, Tenant
    if c.repo.get_tenant("rule") is None:
        c.repo.create_tenant(Tenant("rule", quota_bytes=100, created_at=0))
    day = date(2026, 10, 1)
    at = day_bounds(day)[0] + 60
    for action in ACTION_COUNTERS:
        c.repo.add_audit(AuditEvent("rule", "a", action, created_at=at, details={"tokens": 7}))
    c.repo.add_audit(AuditEvent("rule", "a", "share.grant", created_at=at))  # not counted
    c.repo.rollup_usage(day, snapshot=False)
    row = c.repo.list_usage("rule", day.isoformat(), day.isoformat())[0]
    expected = {k: list(ACTION_COUNTERS.values()).count(k) for k in COUNTERS if k != "llm_tokens"}
    expected["llm_tokens"] = 7 * sum(1 for a in ACTION_COUNTERS if a == LLM_TOKENS_ACTION)
    assert {k: getattr(row, k) for k in COUNTERS} == expected


def test_purges_delete_a_backlog_in_batches(c):
    # one DELETE for a large backlog hits the statement timeout every run; batches always finish
    from giodat.domain import AuditEvent
    from giodat.ports import OutboxMessage

    c.repo.PURGE_BATCH = 2  # Postgres batches; the memory repo has no statement timeout to dodge
    for i in range(5):
        c.repo.add_audit(AuditEvent(tenant_id="acme", actor_id="alice", action="search", created_at=1000.0 + i))
    c.repo.add_audit(AuditEvent(tenant_id="acme", actor_id="alice", action="search", created_at=9000.0))
    assert c.repo.purge_audit(2000.0) == 5
    assert [e.created_at for e in c.repo.list_audit("acme")] == [9000.0]

    c.repo.enqueue([OutboxMessage(topic="t", key=str(i), payload={"i": i}) for i in range(5)])
    assert c.relay.run_once() == 5  # marked sent
    assert c.repo.purge_outbox(time.time() + 60) == 5


def test_expiring_idempotency_keys_clears_a_backlog_larger_than_a_batch(c):
    # one UPDATE for days of keys (housekeeping down a while) passed the 5 s statement timeout and failed every run
    idents(c)
    for i in range(5):
        upload(c, ALICE, f"f{i}.txt", f"backlog {i}".encode(), idem=f"k{i}")
    c.repo.PURGE_BATCH = 2   # Postgres batches; the memory repo has no statement timeout to dodge
    assert c.repo.expire_idempotency_keys(time.time() + 60) == 5
    assert all(c.repo.find_by_idempotency("alice", f"k{i}") is None for i in range(5))


def test_search_terms_are_literal_not_like_wildcards(c):
    # "_" and "%" are LIKE wildcards: unescaped, "a_b" would also find "axb", and "%" everything
    for uid, email in (("a_b", "a_b@acme.test"), ("axb", "axb@acme.test")):
        c.identity.resolve(User(uid, "acme", email=email))
    for tenant in ("t_1", "tx1"):
        c.identity.resolve(User(f"u-{tenant}", tenant))
    c.identity.resolve(User("w", "acme"))  # a user to own the files below
    for name in ("a_b.txt", "axb.txt", "100%.txt", "1000.txt"):
        upload(c, User("w", "acme"), name, f"text of {name}".encode())

    assert [a.user_id for a in c.repo.list_accounts("acme", q="a_b")] == ["a_b"]
    assert [t.tenant_id for t in c.repo.list_tenants(q="t_1")] == ["t_1"]
    assert [r.filename for r in c.repo.list_files("acme", "w", q="a_b")] == ["a_b.txt"]
    assert [r.filename for r in c.repo.list_files("acme", "w", q="0%")] == ["100%.txt"]


def test_audit_retention_removes_whole_months_and_keeps_rows_written_while_a_month_was_missing(c, request):
    # Postgres drops whole months (migration 013); rows written after their month was dropped wait in DEFAULT until
    # the month is back: through the port both stores give the same answers. Two years back: past the floor (023)
    from datetime import datetime, timezone

    from giodat.domain import AuditEvent
    month = datetime(datetime.now(timezone.utc).year - 2, 3, 1, tzinfo=timezone.utc)
    start = month.timestamp()
    if hasattr(c.repo, "pool"):   # its partition, as the owner made the months the retention kept (013)
        request.getfixturevalue("pg_admin").execute("SELECT audit_month_partition(%s)", (month,))
    for i in range(3):
        c.repo.add_audit(AuditEvent(tenant_id="acme", actor_id="alice", action="search", created_at=start + 60 + i))
    end = start + 40 * 86400   # past the month's end: it goes whole
    c.repo.add_audit(AuditEvent(tenant_id="acme", actor_id="alice", action="search", created_at=end + 1))
    assert c.repo.purge_audit(end) == 3
    c.repo.add_audit(AuditEvent(tenant_id="acme", actor_id="bob", action="search", created_at=start + 60))
    c.repo.ensure_audit_partitions()
    assert sorted((e.actor_id, e.created_at) for e in c.repo.list_audit("acme")) == \
        [("alice", end + 1), ("bob", start + 60)]


def test_no_caller_can_purge_audit_rows_younger_than_the_floor(c):
    # a compromised API or worker can't erase recent history (migration 023 refuses it, the memory repo too)
    from giodat.config import AUDIT_RETENTION_MIN_S
    from giodat.domain import AuditEvent
    now = time.time()
    c.repo.add_audit(AuditEvent(tenant_id="acme", actor_id="alice", action="file.download", created_at=now - 3600))
    for cutoff in (now, now - AUDIT_RETENTION_MIN_S + 86400):
        with pytest.raises(ValueError, match="younger than 365 days"):
            c.repo.purge_audit(cutoff)
    assert [e.action for e in c.repo.list_audit("acme")] == ["file.download"]
    assert c.repo.purge_audit(now - AUDIT_RETENTION_MIN_S - 60) == 0   # past the floor: allowed


def test_ai_tokens_are_metered_per_model_with_input_and_output_apart(c):
    # billing (ADR 53): output costs more than input, and models differ; a degraded answer uses no model
    from giodat.ask import AskService
    from giodat.ports import LLMResult
    idents(c)
    upload(c, ALICE, "a.txt", b"tokens are metered per model")
    drain(c)

    class Paid:
        name = "paid"

        def __init__(self, model, i, o):
            self.model, self.i, self.o = model, i, o

        def answer(self, question, sources):
            return LLMResult(text="yes [1]", model=self.model, input_tokens=self.i, output_tokens=self.o)
    for llm in (Paid("claude-big", 100, 20), Paid("claude-big", 50, 5), Paid("local-small", 300, 40)):
        AskService(c.settings, c.search, llm, audit=c.audit).ask(ALICE, "are tokens metered?")
    c.usage.rollup()
    c.usage.rollup()                                   # idempotent: never doubled
    period = c.usage.today().strftime("%Y-%m")
    assert c.usage.ai_tokens("acme", period) == {"claude-big": (150, 25), "local-small": (300, 40)}
    assert c.usage.ai_tokens("other", period) == {}


def test_a_seat_is_a_tenant_user_who_acted_never_a_job_or_an_operator(c):
    from giodat.domain import AuditEvent
    idents(c)
    now = c.usage.clock()
    c.search.search(ALICE, "anything")
    c.search.search(ALICE, "again")                    # once per period, however much
    for actor in ("system", "platform:op1", "nobody-in-acme"):
        c.repo.add_audit(AuditEvent(tenant_id="acme", actor_id=actor, action="admin.user_purge", created_at=now))
    c.usage.rollup()
    c.usage.rollup()
    period = c.usage.today().strftime("%Y-%m")
    assert c.usage.seats("acme", period) == ["alice"]
