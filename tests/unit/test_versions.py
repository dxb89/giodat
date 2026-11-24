"""Versioning + editor role."""
import time

import pytest
from helpers import drain, init_body, upload

from giodat.domain import Conflict, FileStatus, Forbidden, NotFound, QuotaExceeded, User, ValidationError

ALICE = User("alice", "acme", email="alice@acme.com", name="Alice")
BOB = User("bob", "acme", email="bob@acme.com", name="Bob")  # editor
CAROL = User("carol", "acme", email="carol@acme.com")  # viewer
V1 = b"version one talks about the walrus migration"
V2 = b"version two talks about the narwhal rollout"


def setup_file(c):
    for u in (ALICE, BOB, CAROL):
        c.identity.resolve(u)
    fid = upload(c, ALICE, "plan.txt", V1)["file_id"]
    drain(c)
    c.sharing.share(ALICE, fid, {"email": "bob@acme.com", "role": "editor"})
    c.sharing.share(ALICE, fid, {"email": "carol@acme.com"})
    drain(c)
    return fid


def put_version(c, user, fid, data, if_match=None, name="plan.txt", idem=None, verify=True):
    resp = c.uploads.new_version(user, fid, init_body(name, data), idem, if_match)
    if "upload" in resp:
        c.store.upload_post(resp["upload"], data)
        c.uploads.complete(user, fid)
        if verify:
            c.finalizer.finalize(fid, resp["version"])
    return resp


def top(c, user, q):
    # lexical: the vector side always returns the nearest *visible* chunks
    res = c.search.search(user, q, mode="lexical")["results"]
    return (res[0]["file_id"], res[0]["version"]) if res else None


# ------------------------------------------------------------------ lifecycle
def test_new_version_swaps_search_only_when_indexed(c):
    fid = setup_file(c)
    resp = put_version(c, BOB, fid, V2)
    assert resp["version"] == 2 and resp["uploaded_by"] == "bob"
    assert top(c, ALICE, "walrus") == (fid, 1)  # v2 still processing: v1 serves
    assert top(c, ALICE, "narwhal") is None
    drain(c)
    assert top(c, ALICE, "narwhal") == (fid, 2)
    assert top(c, ALICE, "walrus") is None  # old chunks gone
    assert {d["version"] for d in c.index.docs.values()} == {2}
    assert c.repo.get(fid).current_version == 2


def test_failed_new_version_keeps_current(c):
    from giodat.adapters.memory import EICAR
    fid = setup_file(c)
    put_version(c, ALICE, fid, b"infected " + EICAR)
    drain(c)
    latest = c.repo.get(fid)
    assert latest.version == 2 and latest.status == FileStatus.REJECTED and latest.current_version == 1
    assert top(c, ALICE, "walrus") == (fid, 1)
    assert c.uploads.status(ALICE, fid)["current_version"] == 1


def test_late_older_version_never_overrides_newer(c):
    fid = setup_file(c)
    put_version(c, ALICE, fid, V2)                       # v2 uploaded but pipeline paused
    put_version(c, ALICE, fid, b"version three is about the orca plan")  # v3
    # process only v3 first by running the pipeline for it: drain processes both in log order,
    # so force v3 to win by indexing it, then index v2 late
    drain(c)
    assert c.repo.get(fid, 3).status == FileStatus.INDEXED
    assert c.repo.get(fid).current_version == 3
    # replay v2's index step (late delivery): current must stay 3, v2's chunks removed
    c.repo.transition(fid, [FileStatus.INDEXED], FileStatus.EXTRACTED, version=2)
    c.index_stage.handle({"file_id": fid, "version": 2})
    assert c.repo.get(fid).current_version == 3
    assert {d["version"] for d in c.index.docs.values()} == {3}


def test_if_match_prevents_lost_updates(c):
    fid = setup_file(c)
    put_version(c, BOB, fid, V2, if_match=1)  # bob based his edit on v1: ok
    with pytest.raises(Conflict) as exc:
        put_version(c, ALICE, fid, b"alice also edited v1", if_match=1)  # stale
    assert exc.value.code == "version_conflict" and "latest version is 2" in str(exc.value)


def test_identical_content_is_a_noop(c):
    fid = setup_file(c)
    resp = c.uploads.new_version(ALICE, fid, init_body("plan.txt", V1), None, None)
    assert resp["unchanged"] is True and resp["version"] == 1
    assert len(c.repo.list_versions(fid)) == 1


def test_version_idempotency_key(c):
    fid = setup_file(c)
    a = c.uploads.new_version(BOB, fid, init_body("plan.txt", V2), "k1", None)
    b = c.uploads.new_version(BOB, fid, init_body("plan.txt", V2), "k1", None)
    assert a["version"] == b["version"] == 2 and len(c.repo.list_versions(fid)) == 2


def test_multipart_new_version(c):
    fid = setup_file(c)
    big = (" ".join(f"orca{i}" for i in range(300))).encode()
    resp = c.uploads.new_version(ALICE, fid, init_body("plan.txt", big), None, None)
    assert resp["upload"]["type"] == "multipart"
    for p in resp["upload"]["parts"]:
        n = p["n"]
        c.store.upload_url(p["url"], big[(n - 1) * 400:n * 400])
    c.uploads.complete(ALICE, fid)
    drain(c)
    assert c.repo.get(fid).current_version == 2


# ------------------------------------------------------------------ permissions
def test_viewer_cannot_upload_versions_or_see_history(c):
    fid = setup_file(c)
    for action in (lambda: c.uploads.new_version(CAROL, fid, init_body("plan.txt", V2), None, None),
                   lambda: c.uploads.versions(CAROL, fid),
                   lambda: c.uploads.restore(CAROL, fid, 1)):
        with pytest.raises(Forbidden):
            action()
    assert c.uploads.status(CAROL, fid)["role"] == "viewer"


def test_viewer_downloads_only_current_version(c):
    fid = setup_file(c)
    put_version(c, ALICE, fid, V2)
    drain(c)
    assert c.uploads.download_url(CAROL, fid)["version"] == 2
    with pytest.raises(Forbidden):
        c.uploads.download_url(CAROL, fid, version=1)
    assert c.uploads.download_url(BOB, fid, version=1)["version"] == 1  # editors can


def test_editor_cannot_delete_or_manage_shares(c):
    fid = setup_file(c)
    with pytest.raises(Forbidden):
        c.uploads.delete(BOB, fid)
    with pytest.raises(Forbidden):
        c.sharing.share(BOB, fid, {"email": "carol@acme.com", "role": "editor"})
    with pytest.raises(Forbidden):
        c.uploads.delete_version(BOB, fid, 1)


def test_only_uploader_completes_their_version(c):
    fid = setup_file(c)
    resp = c.uploads.new_version(BOB, fid, init_body("plan.txt", V2), None, None)
    c.store.upload_post(resp["upload"], V2)
    with pytest.raises(Forbidden):
        c.uploads.complete(ALICE, fid)
    assert "upload" not in c.uploads.status(ALICE, fid)  # no upload URLs for non-uploaders
    assert "upload" in c.uploads.status(BOB, fid)


def test_role_change_and_listing(c):
    fid = setup_file(c)
    out = c.sharing.share(ALICE, fid, {"email": "carol@acme.com", "role": "editor"})
    assert out["result"] == "updated" and out["created"] is False
    roles = {s["user_id"]: s["role"] for s in c.sharing.list(ALICE, fid)["shares"]}
    assert roles == {"bob": "editor", "carol": "editor"}
    assert c.sharing.share(ALICE, fid, {"email": "carol@acme.com", "role": "editor"})["result"] == "unchanged"
    with pytest.raises(ValidationError):
        c.sharing.share(ALICE, fid, {"email": "carol@acme.com", "role": "admin"})


# ------------------------------------------------------------------ history, restore, delete
def test_history(c):
    fid = setup_file(c)
    put_version(c, BOB, fid, V2)
    drain(c)
    h = c.uploads.versions(ALICE, fid)
    assert h["current_version"] == 2
    assert [(v["version"], v["current"], v["uploaded_by"]) for v in h["versions"]] == \
        [(2, True, "bob"), (1, False, "alice")]


def test_restore_reindexes_without_rescanning(c):
    fid = setup_file(c)
    put_version(c, ALICE, fid, V2)
    drain(c)
    scans = c.scanner.calls
    out = c.uploads.restore(BOB, fid, 1)
    assert out["version"] == 3 and "restored from version 1" in out["comment"]
    drain(c)
    assert c.scanner.calls == scans  # no new scan/extract
    assert top(c, ALICE, "walrus") == (fid, 3)
    assert c.repo.get(fid).current_version == 3
    with pytest.raises(Conflict):
        c.uploads.restore(ALICE, fid, 3)  # already current


def test_a_restore_is_billed_from_when_its_copy_finished(c):
    # its bytes exist once copied: a copy that ends after midnight isn't billed for the day before (ADR 62)
    fid = setup_file(c)
    put_version(c, ALICE, fid, V2)
    drain(c)
    day = c.usage.today()
    held = c.repo.reserved_bytes(ALICE.tenant_id)
    now = [time.time()]
    c.uploads.clock = lambda: now[0]
    copy = c.uploads.store.copy

    def copy_past_midnight(*args):
        copy(*args)
        now[0] += 86400
    c.uploads.store.copy = copy_past_midnight
    c.uploads.restore(BOB, fid, 1)
    c.repo.rollup_usage(day, snapshot=True)
    c.repo.settle_storage(day, day)
    assert c.repo.list_usage(ALICE.tenant_id, day.isoformat(), day.isoformat())[0].storage_bytes == held


def test_a_restore_whose_copy_fails_ends_failed_and_gives_its_bytes_back(c):
    # a storage blip, or the source pruned between the check and the copy: the new version must not sit pending,
    # its bytes reserved, until the pending TTL (a second click would reserve them again)
    fid = setup_file(c)
    put_version(c, ALICE, fid, V2)
    drain(c)
    held = c.repo.reserved_bytes(ALICE.tenant_id)
    copy, calls = c.uploads.store.copy, []

    def artifact_copy_fails(*args):
        calls.append(args)
        if len(calls) == 2:
            raise ConnectionError("storage: 503")
        copy(*args)
    c.uploads.store.copy = artifact_copy_fails
    with pytest.raises(ConnectionError):
        c.uploads.restore(BOB, fid, 1)
    failed = c.repo.get(fid, 3)
    assert failed.status == FileStatus.FAILED and failed.reason_code == "restore_failed"
    assert c.repo.reserved_bytes(ALICE.tenant_id) == held
    deletions = [m for m in c.repo.fetch_outbox() if m.topic == c.settings.topics.deleted]
    assert any(v["version"] == 3 for m in deletions for v in m.payload["versions"])   # what was copied goes
    c.uploads.store.copy = copy
    assert c.uploads.restore(BOB, fid, 1)["version"] == 4   # trying again works


@pytest.mark.parametrize("pruned", ["object_key", "artifact_key"])
def test_a_restore_whose_source_is_pruned_during_the_copy_is_a_conflict_not_an_error(c, pruned):
    # pruned between the check and the copy (its content or its artifact): the same answer as when the check sees it
    # (409), not a 500
    fid = setup_file(c)
    put_version(c, ALICE, fid, V2)
    drain(c)
    src = c.repo.get(fid, 1)
    copy = c.uploads.store.copy

    def pruned_first(*args):
        for bucket in (c.settings.clean_bucket, c.settings.artifacts_bucket):   # an artifact: from both (ADR 70)
            c.store.delete(bucket, getattr(src, pruned))
        copy(*args)
    c.uploads.store.copy = pruned_first
    held = c.repo.reserved_bytes(ALICE.tenant_id)
    with pytest.raises(Conflict, match="no longer available"):
        c.uploads.restore(BOB, fid, 1)
    assert c.repo.get(fid, 3).status == FileStatus.FAILED
    assert c.repo.reserved_bytes(ALICE.tenant_id) == held   # its reservation released, what was copied queued to go
    assert any(v["version"] == 3 for m in c.repo.fetch_outbox() if m.topic == c.settings.topics.deleted
               for v in m.payload["versions"])


def test_delete_version_and_file(c):
    fid = setup_file(c)
    put_version(c, ALICE, fid, V2)
    drain(c)
    with pytest.raises(Conflict):
        c.uploads.delete_version(ALICE, fid, 2)  # current
    used = c.repo.reserved_bytes("acme")
    c.uploads.delete_version(ALICE, fid, 1)
    drain(c)
    assert c.repo.reserved_bytes("acme") == used - len(V1)
    assert c.store.head(c.settings.clean_bucket, c.repo.get(fid, 1).object_key) is None
    with pytest.raises(NotFound):
        c.uploads.delete_version(ALICE, fid, 1)

    c.uploads.delete(ALICE, fid)
    drain(c)
    assert c.repo.reserved_bytes("acme") == 0
    assert c.index.docs == {}
    assert c.store.keys(c.settings.clean_bucket) == [] and c.store.keys(c.settings.artifacts_bucket) == []
    with pytest.raises(NotFound):
        c.uploads.new_version(ALICE, fid, init_body("plan.txt", V2), None, None)


def test_versions_count_against_quota(c):
    fid = setup_file(c)
    c.admin.update_tenant("acme", quota_bytes=len(V1) + len(V2) - 1)
    with pytest.raises(QuotaExceeded):
        c.uploads.new_version(ALICE, fid, init_body("plan.txt", V2), None, None)


def test_retention_prunes_old_versions(c):
    fid = setup_file(c)
    c.admin.update_tenant("acme", keep_versions=1)
    for i in range(3):
        put_version(c, ALICE, fid, f"generation {i} of the plan".encode())
        drain(c)
    assert c.repo.get(fid).current_version == 4
    pruned = c.housekeeper.run_once()["versions_pruned"]
    drain(c)
    assert pruned == 2  # v1, v2 pruned; v3 kept (keep 1 non-current); v4 current
    statuses = {v.version: v.status for v in c.repo.list_versions(fid)}
    assert statuses == {4: FileStatus.INDEXED, 3: FileStatus.INDEXED,
                        2: FileStatus.DELETED, 1: FileStatus.DELETED}
    with pytest.raises(Conflict):
        c.uploads.restore(ALICE, fid, 1)


def test_reconciler_requeues_stuck_versions(c):
    fid = setup_file(c)
    put_version(c, ALICE, fid, V2)
    # lose v2's uploaded message: mark its outbox row sent without publishing
    c.repo.relay_outbox(1000, lambda rows: None)
    rec = c.repo.get(fid, 2)
    c.reconciler.clock = lambda: rec.updated_at + c.settings.stuck_after_s + 1
    assert c.reconciler.run_once()["requeued"] == 1
    drain(c)
    assert c.repo.get(fid).current_version == 2


def test_dedupe_only_matches_the_current_version(c):
    # search and download serve only the current version, so old content re-uploaded
    # as a new file must become a new file, not "already uploaded"
    fid = setup_file(c)
    put_version(c, ALICE, fid, V2, if_match=1)
    drain(c)
    assert c.uploads.versions(ALICE, fid)["current_version"] == 2
    again = c.uploads.init_upload(ALICE, init_body("plan.txt", V1), None)  # same name: only "current" decides
    assert not again.get("deduplicated") and again["file_id"] != fid
    same = c.uploads.init_upload(ALICE, init_body("plan.txt", V2), None)
    assert same["deduplicated"] and same["file_id"] == fid


def test_deleting_a_pending_version_that_verification_just_took_is_refused(c):
    # the owner deletes an editor's v2 while it's pending; verification finishes in between:
    # it's in the pipeline now, so "deleted" would be a lie (it would go on to become current)
    fid = setup_file(c)
    v2 = put_version(c, BOB, fid, V2, verify=False)["version"]
    real = c.repo.transition

    def verification_wins(file_id, from_statuses, to_status, *a, **kw):
        if to_status == FileStatus.DELETED:
            c.repo.transition = real
            c.finalizer.finalize(file_id, v2)  # PENDING -> UPLOADED, just before the delete
        return real(file_id, from_statuses, to_status, *a, **kw)

    c.repo.transition = verification_wins
    with pytest.raises(Conflict) as err:
        c.uploads.delete_version(ALICE, fid, v2)
    assert err.value.code == "not_pending"
    drain(c)
    assert c.repo.get(fid).current_version == v2  # it went live: refusing was the truth


def test_file_activity_is_authorised_in_the_service(c):
    # the check lives in UploadService.activity, not in the API route: any caller gets it
    fid = setup_file(c)
    assert c.uploads.activity(ALICE, fid)["events"]  # owner
    assert c.uploads.activity(BOB, fid)["events"]  # editor
    with pytest.raises(Forbidden):
        c.uploads.activity(CAROL, fid)  # viewer: can see the file, not its history
    with pytest.raises(NotFound):
        c.uploads.activity(User("mallory", "acme"), fid)  # can't see it at all
