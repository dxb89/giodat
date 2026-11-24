"""The runbook's tools (docs/RUNBOOK.md): replaying the dead letter queue, sweeping storage objects no live version
backs. Both are operator commands (python -m giodat admin ...); the choices are the user's of 2026-11-12."""
import time

import pytest
from helpers import drain, upload

from giodat.domain import FileStatus, User, build_object_key

ALICE = User(user_id="alice", tenant_id="acme", email="alice@acme.com")
DAY = 86400


# ------------------------------------------------------------------ orphaned storage objects
def later(days: float):
    now = time.time() + days * DAY
    return lambda: now


def test_the_sweep_finds_objects_no_live_version_backs_and_deletes_nothing_without_delete(c):
    fid = upload(c, ALICE, "kept.txt", b"kept")["file_id"]
    drain(c)
    clean, untrusted, artifacts = c.settings.clean_bucket, c.settings.untrusted_bucket, c.settings.artifacts_bucket
    ghost = build_object_key("acme", "f" + "0" * 31, 1)                 # a version Postgres never heard of
    c.store.put_bytes(untrusted, ghost, b"lost", "text/plain")
    for bucket in (clean, artifacts):   # its artifact, where both releases of ADR 70's move write one
        c.store.put_bytes(bucket, f"artifacts/{ghost}/chunks.json", b"{}", "application/json")
    c.store.put_bytes(clean, "notes/readme.txt", b"not ours", "text/plain")   # a key we don't make: never touched
    before = set(c.store.objects)
    report = c.orphan_sweep.run(delete=False, clock=later(2))
    assert report["orphans"] == [f"{untrusted}/{ghost}", f"{clean}/artifacts/{ghost}/chunks.json",
                                 f"{artifacts}/artifacts/{ghost}/chunks.json"]
    assert report["deleted"] == 0 and report["unrecognised"] == 1
    assert set(c.store.objects) == before                               # a dry run
    assert c.repo.get(fid).status == FileStatus.INDEXED


def test_with_delete_the_sweep_removes_only_orphans_older_than_a_day(c):
    fid = upload(c, ALICE, "kept.txt", b"kept")["file_id"]
    drain(c)
    live = {k for k in c.store.objects}
    ghost = build_object_key("acme", "f" + "1" * 31, 1)
    c.store.put_bytes(c.settings.untrusted_bucket, ghost, b"lost", "text/plain")
    # an in-flight upload can look orphaned for a moment: a fresh object is never deleted
    assert c.orphan_sweep.run(delete=True, clock=later(0.5))["deleted"] == 0
    report = c.orphan_sweep.run(delete=True, clock=later(2))
    assert report["deleted"] == 1 and (c.settings.untrusted_bucket, ghost) not in c.store.objects
    assert live <= set(c.store.objects) and c.repo.get(fid).status == FileStatus.INDEXED


def test_a_dead_versions_bytes_whose_deletion_was_lost_are_orphans(c):
    fid = upload(c, ALICE, "gone.txt", b"gone")["file_id"]
    drain(c)
    c.uploads.delete(ALICE, fid)                       # the deletion message is never delivered: no drain
    report = c.orphan_sweep.run(delete=True, clock=later(2))
    assert report["deleted"] >= 1
    assert not [k for (_, k) in c.store.objects if fid in k]


# ------------------------------------------------------------------ replaying the dead letter queue
def dead_letter(c, stage: str, topic: str, value: dict, failed_at: float) -> None:
    c.bus.publish(c.settings.topics.dlq, value.get("file_id", ""), {
        "stage": stage, "source_topic": topic, "value": value, "error": "boom", "attempts": 3,
        "failed_at": failed_at})


def test_a_dry_run_counts_the_dead_letters_and_replays_none(c):
    t = c.settings.topics
    dead_letter(c, "scan", t.uploaded, {"file_id": "f1"}, time.time() - 60)
    dead_letter(c, "index", t.extracted, {"file_id": "f2"}, time.time() - 60)
    replay = c.dlq_replay()
    assert replay.run(apply=False) == {"replayable": {"scan": 1, "index": 1}, "replayed": 0, "refused": 0}
    assert c.bus.messages(t.uploaded) == [] and c.bus.messages(t.extracted) == []


def test_replaying_sends_each_dead_letter_back_to_its_stage_once(c):
    # no stage filter: Kafka commits one offset per partition, so skipping entries would lose them; replaying all is
    # safe, every consumer is idempotent
    t = c.settings.topics
    dead_letter(c, "scan", t.uploaded, {"file_id": "f1"}, time.time() - 60)
    dead_letter(c, "index", t.extracted, {"file_id": "f2"}, time.time() - 60)
    assert c.dlq_replay().run(apply=True)["replayed"] == 2
    assert c.bus.messages(t.uploaded) == [{"file_id": "f1"}] and c.bus.messages(t.extracted) == [{"file_id": "f2"}]
    assert c.dlq_replay().run(apply=True)["replayed"] == 0             # a second run: committed, not again


def test_a_dead_letter_naming_a_topic_that_isnt_a_stage_is_never_replayed(c):
    # integrity (security class 16): a forged or the retrier's "invalid envelope" entry can't route anywhere
    dead_letter(c, "retrier", "files.retry.10s", {"file_id": "f1"}, time.time() - 60)
    dead_letter(c, "scan", "users.secrets", {"file_id": "f2"}, time.time() - 60)
    out = c.dlq_replay().run(apply=True)
    assert out["replayed"] == 0 and out["refused"] == 2
    assert c.bus.messages("files.retry.10s") == [] and c.bus.messages("users.secrets") == []


def test_a_message_that_dead_letters_again_during_the_replay_waits_for_the_next_one(c):
    # a permanent error goes straight back to the DLQ: replaying until the end would loop on it
    t = c.settings.topics
    replay = c.dlq_replay()
    dead_letter(c, "scan", t.uploaded, {"file_id": "f1"}, replay.started_at + 5)
    assert replay.run(apply=True)["replayed"] == 0


def test_the_replay_gives_up_on_a_malformed_entry_without_stopping():
    from giodat.adapters.memory import MemoryBus, MemoryConsumer
    from giodat.worker import DlqReplay
    bus = MemoryBus()
    bus.publish("files.dlq", "k", {"no": "envelope"})
    bus.publish("files.dlq", "k", {"stage": "scan", "source_topic": "files.uploaded", "value": {"file_id": "f"},
                                   "failed_at": 0})
    r = DlqReplay(MemoryConsumer(bus, ["files.dlq"]), bus, {"files.uploaded"})
    assert r.run(apply=True) == {"replayable": {"scan": 1}, "replayed": 1, "refused": 1}
    assert bus.messages("files.uploaded") == [{"file_id": "f"}]


@pytest.mark.parametrize("apply", [False, True])
def test_the_replay_ends_when_the_queue_is_drained(c, apply):
    assert c.dlq_replay().run(apply=apply)["replayed"] == 0


def test_the_admin_command_runs_both_tools_and_the_other_actions_still_need_a_target(c):
    import argparse

    from giodat.__main__ import run_admin
    ns = dict(target=None, quota_gb=None, plan=None, rate_multiplier=None, name=None, keep_versions=None,
              dry_run=False, delete=False)
    assert run_admin(c, argparse.Namespace(action="sweep-orphans", **ns))["deleted"] == 0
    assert run_admin(c, argparse.Namespace(action="dlq-replay", **{**ns, "dry_run": True}))["replayed"] == 0
    assert run_admin(c, argparse.Namespace(action="move-artifacts", **{**ns, "dry_run": True})) == \
        {"moved": 0, "copies_removed": 0, "gone": 0, "apply": False}
    with pytest.raises(SystemExit, match="needs a target"):
        run_admin(c, argparse.Namespace(action="user-purge", **ns))


def test_deleting_orphans_is_audited_in_each_tenant_they_belong_to(c):
    ghost = build_object_key("acme", "f" + "2" * 31, 1)
    c.store.put_bytes(c.settings.untrusted_bucket, ghost, b"lost", "text/plain")
    c.store.put_bytes(c.settings.clean_bucket, f"artifacts/{ghost}/chunks.json", b"{}", "application/json")
    c.orphan_sweep.run(delete=False, clock=later(2))
    assert [e for e in c.repo.list_audit("acme") if e.action == "storage.orphans_deleted"] == []   # a dry run
    c.orphan_sweep.run(delete=True, clock=later(2))
    (event,) = [e for e in c.repo.list_audit("acme") if e.action == "storage.orphans_deleted"]
    assert event.actor_id == "system" and event.details["count"] == 2


def test_a_sweep_that_fails_midway_still_audits_what_it_deleted(c):
    for n in ("3", "4"):
        c.store.put_bytes(c.settings.untrusted_bucket, build_object_key("acme", "f" + n * 31, 1), b"x", "text/plain")
    real, calls = c.store.delete, []

    def failing_second(bucket, key):
        calls.append(key)
        if len(calls) == 2:
            raise ConnectionError("storage went away")
        real(bucket, key)
    c.store.delete = failing_second
    with pytest.raises(ConnectionError):
        c.orphan_sweep.run(delete=True, clock=later(2))
    (event,) = [e for e in c.repo.list_audit("acme") if e.action == "storage.orphans_deleted"]
    assert event.details["count"] == 1
