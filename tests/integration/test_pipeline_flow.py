"""Whole pipeline in-process: API services -> outbox -> relay -> every stage ->
index -> search, with real extractors (in the sandbox) and in-memory infra."""
import pytest
from helpers import drain, init_body, make_docx, make_pdf, sha, upload

from searchsvc.adapters.extractors import SandboxedExtractor
from searchsvc.adapters.memory import EICAR
from searchsvc.domain import FileStatus, User

ALICE = User("alice", "acme")


@pytest.fixture
def c(c):
    c.extract_stage.extractor = SandboxedExtractor(timeout_s=30)
    return c


def status(c, file_id):
    return c.repo.get(file_id).status


def test_three_formats_end_to_end(c):
    files = {
        # long pages so the page-2 phrase lands in a chunk that *starts* on page 2
        "report.pdf": make_pdf(["Quarterly revenue grew in EMEA " + "filler " * 45,
                                "background " * 40 + "Kafka migration finished"]),
        "notes.docx": make_docx(["Elasticsearch shard sizing notes", "Keep shards under fifty gigabytes"]),
        "todo.txt": b"remember to rotate the clamav signatures weekly",
    }
    ids = {name: upload(c, ALICE, name, data)["file_id"] for name, data in files.items()}
    drain(c)
    assert {n: status(c, i) for n, i in ids.items()} == {n: FileStatus.INDEXED for n in ids}

    def top(q):
        return c.search.search(ALICE, q, k=3)["results"][0]["file_id"]
    assert top("revenue EMEA") == ids["report.pdf"]
    assert top("shard sizing") == ids["notes.docx"]
    assert top("clamav signatures") == ids["todo.txt"]
    page = c.search.search(ALICE, "kafka migration", k=1, mode="lexical")["results"][0]["page"]
    assert page == 2


def test_multipart_upload_end_to_end(c):
    data = (" ".join(f"token{i}" for i in range(400))).encode()  # > threshold -> multipart
    rec = upload(c, ALICE, "big.txt", data)
    assert c.repo.get(rec["file_id"]).upload_id
    drain(c)
    assert status(c, rec["file_id"]) == FileStatus.INDEXED
    assert c.search.search(ALICE, "token399", mode="lexical")["results"][0]["file_id"] == rec["file_id"]


def test_bad_files_never_reach_the_index(c):
    virus = upload(c, ALICE, "v.txt", b"totally fine " + EICAR)["file_id"]
    fake = upload(c, ALICE, "fake.docx", b"just text pretending to be docx")["file_id"]
    corrupt = upload(c, ALICE, "broken.pdf", b"%PDF-1.4\n" + b"\x00garbage" * 50)["file_id"]
    drain(c)
    assert status(c, virus) == FileStatus.REJECTED
    assert status(c, fake) == FileStatus.REJECTED
    assert status(c, corrupt) == FileStatus.FAILED
    assert c.index.docs == {}
    assert c.store.keys(c.settings.untrusted_bucket) == []  # nothing left in untrusted


def test_redelivered_messages_are_harmless(c):
    rec = upload(c, ALICE, "a.txt", b"exactly once effects from at least once delivery")
    drain(c)
    docs_before = dict(c.index.docs)
    calls_before = c.scanner.calls
    # replay every message ever published on every topic (broker redelivery / relay crash)
    for topic, msgs in list(c.bus.log.items()):
        for key, value in list(msgs):
            c.bus.publish(topic, key, value)
    drain(c)
    assert status(c, rec["file_id"]) == FileStatus.INDEXED
    assert c.index.docs == docs_before
    assert c.scanner.calls == calls_before


def test_delete_purges_index_and_storage(c):
    rec = upload(c, ALICE, "a.txt", b"temporary secret plans")
    drain(c)
    c.uploads.delete(ALICE, rec["file_id"])
    drain(c)
    assert c.search.search(ALICE, "secret plans")["results"] == []
    for bucket in (c.settings.untrusted_bucket, c.settings.clean_bucket, c.settings.quarantine_bucket):
        assert c.store.keys(bucket) == []


def test_tenant_isolation_end_to_end(c):
    upload(c, ALICE, "a.txt", b"acme confidential roadmap")
    upload(c, User("eve", "evilcorp"), "e.txt", b"evilcorp roadmap")
    drain(c)
    for user, expected in ((ALICE, "a.txt"), (User("eve", "evilcorp"), "e.txt")):
        names = {r["filename"] for r in c.search.search(user, "roadmap")["results"]}
        assert names == {expected}


def test_lost_storage_event_recovered_by_reconciler(c):
    data = b"the event for this upload was lost"
    resp = c.uploads.init_upload(ALICE, init_body("lost.txt", data), None)
    c.store.upload_post(resp["upload"], data)  # client never calls complete, no event
    rec = c.repo.get(resp["file_id"])
    c.reconciler.clock = lambda: rec.created_at + c.settings.reconcile_after_s + 1
    c.reconciler.run_once()
    drain(c)
    assert status(c, rec.file_id) == FileStatus.INDEXED
    assert sha(data) == rec.sha256


def test_collaboration_journey(c):
    """Owner uploads; editor ships v2; viewer searches & asks; owner restores v1;
    every step lands in the audit log."""
    from searchsvc.domain import User
    alice = User("alice", "acme", email="alice@acme.com", name="Alice")
    bob = User("bob", "acme", email="bob@acme.com", name="Bob")
    carol = User("carol", "acme", email="carol@acme.com", name="Carol")
    admin = User("root", "acme", roles=("tenant_admin",))
    for u in (alice, bob, carol, admin):
        c.identity.resolve(u)

    fid = upload(c, alice, "spec.pdf", make_pdf(["The quokka service stores data in Postgres."]))["file_id"]
    drain(c)
    c.sharing.share(alice, fid, {"email": "bob@acme.com", "role": "editor"})
    c.sharing.share(alice, fid, {"email": "carol@acme.com", "role": "viewer"})
    drain(c)

    v2 = make_pdf(["The quokka service now stores data in Cassandra."])
    resp = c.uploads.new_version(bob, fid, init_body("spec.pdf", v2), None, 1)
    c.store.upload_post(resp["upload"], v2)
    c.uploads.complete(bob, fid)
    drain(c)

    answer = c.ask.ask(carol, "Where does the quokka service store data?")
    assert "Cassandra" in answer["answer"] and answer["citations"][0]["version"] == 2

    c.uploads.restore(alice, fid, 1)
    drain(c)
    answer = c.ask.ask(carol, "Where does the quokka service store data?")
    assert "Postgres" in answer["answer"] and answer["citations"][0]["version"] == 3

    actions = [e["action"] for e in c.audit.query(c.identity.resolve(admin), file_id=fid, limit=200)["events"]]
    assert {"file.upload_started", "share.grant", "version.upload_started", "version.restore"} <= set(actions)
