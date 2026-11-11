import pytest
from helpers import drain, upload

from giodat.domain import (
    AccountStatus,
    Conflict,
    FileStatus,
    Forbidden,
    NotFound,
    TenantStatus,
    User,
    ValidationError,
    download_content_type,
    normalize_email,
)

ALICE = User("alice", "acme", email="Alice@Acme.com", name="Alice A")
BOB = User("bob", "acme", email="bob@acme.com", name="Bob B")
EVE = User("eve", "evilcorp", email="eve@evil.com")
TEXT = b"quarterly kafka migration plan with elasticsearch shard sizing"


def login(c, *users):
    for u in users:
        c.identity.resolve(u)


# ------------------------------------------------------------------ identity
def test_first_login_provisions_tenant_and_user(c):
    ident = c.identity.resolve(ALICE)
    assert ident.tenant.tenant_id == "acme" and ident.tenant.quota_bytes == c.settings.tenant_quota_bytes
    assert ident.account.email == "alice@acme.com" and ident.account.display_name == "Alice A"
    assert c.repo.get_tenant("acme") and c.repo.get_account("alice")


def test_profile_changes_are_synced(c):
    c.identity.resolve(ALICE)
    c.identity.invalidate()
    c.identity.resolve(User("alice", "acme", email="alice@new.acme.com", name="Alice Z"))
    a = c.repo.get_account("alice")
    assert (a.email, a.display_name) == ("alice@new.acme.com", "Alice Z")


def test_suspended_tenant_and_deactivated_user_are_rejected(c):
    login(c, ALICE, BOB)
    c.admin.set_tenant_status("acme", TenantStatus.SUSPENDED)
    with pytest.raises(Forbidden, match="suspended"):
        c.identity.resolve(BOB)
    c.admin.set_tenant_status("acme", TenantStatus.ACTIVE)
    c.admin.set_user_status("bob", AccountStatus.DEACTIVATED)
    with pytest.raises(Forbidden, match="deactivated"):
        c.identity.resolve(BOB)
    assert c.identity.resolve(ALICE)


def test_cache_bounds_db_reads_and_ttl_applies_out_of_process_changes(c):
    now = [1000.0]
    c.identity.clock = lambda: now[0]
    c.identity.resolve(ALICE)
    calls = []
    original = c.repo.get_tenant
    c.repo.get_tenant = lambda t: calls.append(t) or original(t)
    for _ in range(50):
        c.identity.resolve(ALICE)
    assert calls == []  # served from cache
    c.repo.update_tenant("acme", status=TenantStatus.SUSPENDED)  # e.g. another process
    c.identity.resolve(ALICE)  # still cached
    now[0] += c.settings.identity_cache_ttl_s + 1
    with pytest.raises(Forbidden):
        c.identity.resolve(ALICE)


def test_a_change_made_in_one_api_process_applies_at_once_in_the_others(c):
    # two API processes (the public api and api-internal) share a broadcast (Redis): a suspension made through one
    # isn't served from the other's cache for identity_cache_ttl_s
    from giodat.adapters.memory import MemoryInvalidations
    from giodat.identity import IdentityService
    bus, now = MemoryInvalidations(), [1000.0]
    here, there = (IdentityService(c.settings, c.repo, clock=lambda: now[0], invalidations=bus) for _ in range(2))
    for ident in (here, there):
        ident.resolve(ALICE), ident.resolve(BOB)
    c.repo.update_account("bob", status=AccountStatus.DEACTIVATED)
    here.invalidate(user_id="bob")
    with pytest.raises(Forbidden, match="deactivated"):
        there.resolve(BOB)                                    # no time has passed
    assert there.resolve(ALICE)                               # only bob was dropped
    c.repo.update_tenant("acme", status=TenantStatus.SUSPENDED)
    here.invalidate(tenant_id="acme")
    with pytest.raises(Forbidden, match="suspended"):
        there.resolve(ALICE)


def test_a_change_broadcast_while_a_lookup_is_loading_is_not_cached_over(c):
    # resolve() reads the old state, the change commits and its broadcast evicts, then resolve() would store the old
    # state it read for another TTL; it must not cache a load an invalidation overtook
    from giodat.adapters.memory import MemoryInvalidations
    from giodat.identity import IdentityService
    bus = MemoryInvalidations()
    here, there = (IdentityService(c.settings, c.repo, invalidations=bus) for _ in range(2))
    there.resolve(ALICE)
    there.invalidate()                                        # empty: the next resolve() loads
    real = c.repo.get_account

    def get_account_then_the_change_lands(user_id):           # the competing step, at the right moment
        account = real(user_id)                               # the old state, read
        c.repo.update_account("alice", status=AccountStatus.DEACTIVATED)
        here.invalidate(user_id="alice")                      # committed and broadcast meanwhile
        return account
    c.repo.get_account = get_account_then_the_change_lands
    assert there.resolve(ALICE)                               # answered from what it read: fine, once
    c.repo.get_account = real
    with pytest.raises(Forbidden, match="deactivated"):
        there.resolve(ALICE)                                  # but not cached: the next one reads again


def test_cache_size_is_bounded(c):
    # one entry per user ever seen would grow with the user base; the cache is
    # emptied when full, so it stays bounded and every user still resolves
    c.identity.MAX_CACHE = 3
    for n in range(10):
        assert c.identity.resolve(User(f"user{n}", "acme")).account.user_id == f"user{n}"
        assert len(c.identity._cache) <= 3


def test_user_cannot_switch_tenants(c):
    c.identity.resolve(ALICE)
    c.identity.invalidate()
    with pytest.raises(Forbidden, match="organisation"):
        c.identity.resolve(User("alice", "evilcorp"))


def test_duplicate_email_in_tenant_does_not_block_login(c):
    c.identity.resolve(BOB)
    ident = c.identity.resolve(User("bob2", "acme", email="bob@acme.com"))
    assert ident.account.email is None  # first owner of the address keeps it


def test_email_change_to_a_taken_address_does_not_block_login(c):
    # e.g. the IdP renames a user to an address a former colleague's account still holds
    c.identity.resolve(BOB)
    c.identity.resolve(User("carol", "acme", email="carol@acme.com"))
    c.identity.invalidate()
    ident = c.identity.resolve(User("carol", "acme", email="bob@acme.com", name="Carol C"))
    assert ident.account.email == "carol@acme.com"  # the address stays with its first owner
    assert ident.account.display_name == "Carol C"  # other profile changes still apply
    assert c.repo.find_account_by_email("acme", "bob@acme.com").user_id == "bob"


def test_rate_multiplier_scales_limits(c):
    from giodat.config import RateLimit
    c.identity.resolve(ALICE)
    c.admin.update_tenant("acme", rate_multiplier=5)
    ident = c.identity.resolve(ALICE)
    assert ident.scale(RateLimit(60, 10)) == RateLimit(300, 50)


def test_per_tenant_quota(c):
    from helpers import init_body

    from giodat.domain import QuotaExceeded
    c.identity.resolve(ALICE)
    c.admin.update_tenant("acme", quota_bytes=100)
    with pytest.raises(QuotaExceeded):
        c.uploads.init_upload(ALICE, init_body("a.txt", b"x" * 101), None)
    assert c.uploads.init_upload(ALICE, init_body("a.txt", b"x" * 100), None)["status"] == "pending"


# ------------------------------------------------------------------ sharing
def shared_file(c):
    login(c, ALICE, BOB, EVE)
    rec = upload(c, ALICE, "plan.txt", TEXT)
    drain(c)
    return rec["file_id"]


def test_share_makes_file_searchable_and_downloadable_for_recipient(c):
    fid = shared_file(c)
    assert c.search.search(BOB, "kafka migration")["results"] == []
    with pytest.raises(NotFound):
        c.uploads.download_url(BOB, fid)

    out = c.sharing.share(ALICE, fid, {"email": " BOB@acme.com "})
    assert out["created"] and out["shared_with"]["user_id"] == "bob"
    drain(c)  # files.acl -> index worker rewrites chunk ACLs

    hit = c.search.search(BOB, "kafka migration")["results"][0]
    assert hit["file_id"] == fid and hit["shared"] is True and hit["owner_name"] == "Alice A"
    assert c.uploads.status(BOB, fid)["shared"] is True
    assert "upload" not in c.uploads.status(BOB, fid)
    assert c.uploads.download_url(BOB, fid)["filename"] == "plan.txt"


def test_recipient_cannot_manage_or_delete(c):
    fid = shared_file(c)
    c.sharing.share(ALICE, fid, {"email": "bob@acme.com"})
    # bob can see the file, so he gets 403 (not 404) for owner-only actions
    for action in (lambda: c.uploads.delete(BOB, fid), lambda: c.sharing.list(BOB, fid),
                   lambda: c.sharing.share(BOB, fid, {"email": "alice@acme.com"})):
        with pytest.raises(Forbidden):
            action()


def test_unshare_revokes_search_and_download(c):
    fid = shared_file(c)
    c.sharing.share(ALICE, fid, {"email": "bob@acme.com"})
    drain(c)
    c.sharing.unshare(ALICE, fid, "bob")
    drain(c)
    assert c.search.search(BOB, "kafka migration")["results"] == []
    with pytest.raises(NotFound):
        c.uploads.download_url(BOB, fid)
    with pytest.raises(NotFound):
        c.sharing.unshare(ALICE, fid, "bob")


def test_share_is_idempotent_and_listed(c):
    fid = shared_file(c)
    assert c.sharing.share(ALICE, fid, {"email": "bob@acme.com"})["created"] is True
    assert c.sharing.share(ALICE, fid, {"email": "bob@acme.com"})["created"] is False
    shares = c.sharing.list(ALICE, fid)["shares"]
    assert [(s["user_id"], s["email"], s["display_name"]) for s in shares] == [("bob", "bob@acme.com", "Bob B")]


@pytest.mark.parametrize("email,exc", [
    ("eve@evil.com", NotFound),        # other tenant: indistinguishable from unknown
    ("nobody@acme.com", NotFound),
    ("not-an-email", ValidationError),
    ("alice@acme.com", ValidationError),  # yourself
])
def test_share_rejections(c, email, exc):
    fid = shared_file(c)
    with pytest.raises(exc):
        c.sharing.share(ALICE, fid, {"email": email})


def test_cannot_share_with_deactivated_or_dead_files(c):
    fid = shared_file(c)
    c.admin.set_user_status("bob", AccountStatus.DEACTIVATED)
    with pytest.raises(Conflict):
        c.sharing.share(ALICE, fid, {"email": "bob@acme.com"})
    c.uploads.delete(ALICE, fid)
    c.admin.set_user_status("bob", AccountStatus.ACTIVE)
    with pytest.raises(NotFound):  # deleted files no longer exist for sharing
        c.sharing.share(ALICE, fid, {"email": "bob@acme.com"})


def test_share_before_indexing_finishes_still_applies(c):
    """Share lands while the file is mid-pipeline: the ACL event is skipped
    (not indexed yet) and the index stage must pick up the new ACL."""
    login(c, ALICE, BOB)
    rec = upload(c, ALICE, "early.txt", TEXT)
    c.sharing.share(ALICE, rec["file_id"], {"email": "bob@acme.com"})
    drain(c)
    assert c.search.search(BOB, "kafka migration")["results"][0]["file_id"] == rec["file_id"]


def test_acl_change_during_indexing_is_reconciled(c):
    login(c, ALICE, BOB)
    rec = upload(c, ALICE, "race.txt", TEXT)
    original = c.index.bulk_index

    def share_mid_index(docs):  # share commits after the index stage loaded the record
        original(docs)
        c.sharing.share(ALICE, rec["file_id"], {"email": "bob@acme.com"})
    c.index.bulk_index = share_mid_index
    drain(c)
    assert all("bob" in d["acl"] for d in c.index.docs.values())


# ------------------------------------------------------------------ admin purge
def _purge_done(c, tenant="acme"):
    return [e.details for e in c.repo.list_audit(tenant, limit=50) if e.action == "admin.user_purge_done"]


def test_purge_user_deactivates_at_once_and_a_job_deletes_owned_files_and_revokes_received_shares(c):
    # design review 7c: a user with thousands of files can't time the request out; the deleter worker does the work
    login(c, ALICE, BOB)
    mine = upload(c, BOB, "bob.txt", b"bob private notes about budgets")["file_id"]
    alices = upload(c, ALICE, "plan.txt", TEXT)["file_id"]
    drain(c)
    c.sharing.share(ALICE, alices, {"email": "bob@acme.com"})
    drain(c)

    result = c.admin.purge_user("bob")
    assert result == {"user_id": "bob", "status": "purging"}
    with pytest.raises(Forbidden):
        c.identity.resolve(BOB)                               # locked out at once
    assert c.repo.get(mine).status != FileStatus.DELETED      # the job hasn't run yet
    drain(c)
    assert _purge_done(c) == [{"target_user": "bob", "files_deleted": 1, "shares_revoked": 1}]
    assert c.repo.get(mine).status == FileStatus.DELETED
    assert c.repo.get(alices).acl == []
    assert all(d["file_id"] != mine and "bob" not in d["acl"] for d in c.index.docs.values())
    with pytest.raises(Forbidden):
        c.identity.resolve(BOB)


def test_a_purge_message_nobody_requested_purges_no_one(c):
    # a forged purge (through a retry topic) must not deactivate a user or delete their files: Postgres must hold
    # the request, for that user in that tenant
    from giodat.messages import purge_message
    login(c, ALICE, BOB)
    mine = upload(c, BOB, "bob.txt", b"bob private notes about budgets")["file_id"]
    drain(c)
    c.admin.purge_step(purge_message(c.settings.topics.deleted, "bob", "acme", None).payload)
    assert c.identity.resolve(BOB).user.user_id == "bob"                 # still active
    assert c.repo.get(mine).status != FileStatus.DELETED
    c.admin.purge_user("bob")                                            # a real request, in acme
    c.admin.purge_step(purge_message(c.settings.topics.deleted, "bob", "other-tenant", None).payload)
    assert c.repo.get(mine).status != FileStatus.DELETED                 # the message names another tenant


def test_reactivating_a_user_withdraws_their_purge_request(c):
    # a purge requested, then the user reactivated (a mistake undone): a purge message still queued, replayed or
    # forged must find no request left
    from giodat.domain import AccountStatus
    from giodat.messages import purge_message
    login(c, ALICE, BOB)
    mine = upload(c, BOB, "bob.txt", b"bob private notes about budgets")["file_id"]
    drain(c)
    c.admin.purge_user("bob")
    c.admin.set_user_status("bob", AccountStatus.ACTIVE)
    c.admin.purge_step(purge_message(c.settings.topics.deleted, "bob", "acme", None).payload)
    assert c.repo.get(mine).status != FileStatus.DELETED
    assert c.identity.resolve(BOB).user.user_id == "bob"


def test_a_large_purge_runs_in_batches_and_counts_every_file_once(c):
    login(c, BOB)
    files = [upload(c, BOB, f"b{n}.txt", f"bob file number {n}".encode())["file_id"] for n in range(5)]
    drain(c)
    c.admin.PURGE_BATCH = 2                                   # each message ends at most 2 files, then re-queues
    c.admin.purge_user("bob")
    drain(c)
    assert all(c.repo.get(f).status == FileStatus.DELETED for f in files)
    assert _purge_done(c) == [{"target_user": "bob", "files_deleted": 5, "shares_revoked": 0}]


def test_a_purge_revokes_more_shares_than_one_batch_holds(c):
    login(c, ALICE, BOB)
    bobs = upload(c, BOB, "b.txt", b"bob file to purge")["file_id"]
    alices = [upload(c, ALICE, f"a{n}.txt", f"alice file {n}".encode())["file_id"] for n in range(3)]
    drain(c)
    for f in alices:
        c.sharing.share(ALICE, f, {"email": "bob@acme.com"})
    drain(c)
    c.admin.PURGE_BATCH = 2                                   # 1 file + 1 share, then the 2 other shares
    c.admin.purge_user("bob")
    drain(c)
    assert c.repo.files_shared_with("bob") == [] and c.repo.get(bobs).status == FileStatus.DELETED
    assert _purge_done(c) == [{"target_user": "bob", "files_deleted": 1, "shares_revoked": 3}]


def test_a_purge_step_for_an_account_that_no_longer_exists_does_nothing(c):
    from giodat.messages import purge_message
    msg = purge_message(c.settings.topics.deleted, "ghost", "acme", None)
    before = len(c.repo.fetch_outbox())
    c.admin.purge_step(msg.payload)                           # e.g. redelivered after the user was removed
    assert len(c.repo.fetch_outbox()) == before and _purge_done(c) == []


def test_a_purge_queued_before_a_crash_still_deactivates_and_deletes(c):
    # the job is queued first, then the user deactivated: if the request dies in between, the job does both
    login(c, BOB)
    mine = upload(c, BOB, "bob.txt", b"bob private notes about budgets")["file_id"]
    drain(c)
    real = c.repo.update_account

    def crash(*a, **kw):
        raise RuntimeError("the API process died")
    c.repo.update_account = crash
    with pytest.raises(RuntimeError):
        c.admin.purge_user("bob")
    c.repo.update_account = real
    drain(c)
    assert c.repo.get_account("bob").status == AccountStatus.DEACTIVATED
    assert c.repo.get(mine).status == FileStatus.DELETED


# ------------------------------------------------------------------ download safety helpers
def test_content_disposition_is_attachment_and_injection_safe():
    from giodat.adapters.http_headers import content_disposition
    cd = content_disposition('evil"; filename="x.html\r\n.txt')
    assert cd.startswith("attachment; filename=\"")
    assert "\r" not in cd and "\n" not in cd and cd.count('"') == 2
    assert "filename*=UTF-8''" in cd
    assert content_disposition("résumé.pdf").endswith("r%C3%A9sum%C3%A9.pdf")


def test_download_content_type_never_html():
    assert download_content_type("text/markdown") == "text/plain; charset=utf-8"
    assert download_content_type("application/pdf") == "application/pdf"


def test_normalize_email():
    assert normalize_email(" A@B.co ") == "a@b.co"
    assert normalize_email("a@b") is None and normalize_email(None) is None
