"""Telling an outage from a lost message: a stage worker that hits a transient failure asks
its own dependencies whether they're up, and records "stage S: dependency down" while one
isn't. The reconciler doesn't count attempts for a stage in an outage (ADR 23)."""
import pytest

from giodat.outage import OutageWatch, stale_after_s


def down(timeout):
    raise ConnectionError("not answering")


def up(timeout):
    return None


# ------------------------------------------------------------------ the flag
def test_an_outage_flag_keeps_its_start_and_is_fresh_while_refreshed(c):
    c.repo.mark_stage_down("scan", now=100.0, fresh_after=0.0)
    c.repo.mark_stage_down("scan", now=160.0, fresh_after=0.0)  # still down: refreshed, the start stays
    assert c.repo.stage_down_since("scan", fresh_after=150.0) == 100.0
    assert c.repo.stage_down_since("scan", fresh_after=161.0) is None  # nobody refreshed it since
    assert c.repo.stage_down_since("index", fresh_after=0.0) is None
    c.repo.clear_stage_down("scan")
    assert c.repo.stage_down_since("scan", fresh_after=0.0) is None
    c.repo.clear_stage_down("scan")  # clearing twice is fine


def test_a_stale_flag_left_behind_starts_a_new_outage_afresh(c):
    # a dead worker's flag nobody cleared: the next outage begins now, not back then
    c.repo.mark_stage_down("scan", now=100.0, fresh_after=0.0)
    c.repo.mark_stage_down("scan", now=1000.0, fresh_after=700.0)  # last seen at 100: stale by now
    assert c.repo.stage_down_since("scan", fresh_after=700.0) == 1000.0


# ------------------------------------------------------------------ the watch
def watch(c, pings, now=1000.0):
    return OutageWatch("scan", c.repo, pings, stale_after=stale_after_s(c.settings), clock=lambda: now)


def test_a_transient_failure_with_a_dependency_down_raises_the_flag(c):
    watch(c, {"storage": up, "clamav": down}).failing()
    assert c.repo.stage_down_since("scan", fresh_after=0.0) == 1000.0


def test_a_transient_failure_with_every_dependency_up_is_the_files_own_problem(c):
    # a file that makes clamd error every time, while clamd answers: no outage, it must count
    watch(c, {"storage": up, "clamav": up}).failing()
    assert c.repo.stage_down_since("scan", fresh_after=0.0) is None


def test_a_success_clears_the_flag_this_worker_raised(c):
    w = watch(c, {"clamav": down})
    w.failing()
    w.ok()
    assert c.repo.stage_down_since("scan", fresh_after=0.0) is None


def test_a_success_writes_nothing_unless_this_worker_raised_the_flag(c):
    # normal traffic costs no database writes; another worker's flag goes stale on its own
    c.repo.mark_stage_down("scan", now=1000.0, fresh_after=0.0)
    calls = []
    real = c.repo.clear_stage_down
    c.repo.clear_stage_down = lambda stage: (calls.append(stage), real(stage))
    watch(c, {"clamav": up}).ok()
    assert calls == [] and c.repo.stage_down_since("scan", fresh_after=0.0) == 1000.0


def test_a_broken_flag_store_never_breaks_message_handling(c):
    def boom(stage, now, fresh_after):
        raise RuntimeError("database away")

    c.repo.mark_stage_down = boom
    w = watch(c, {"clamav": down})
    w.failing()  # logged, not raised
    assert not w.raised  # nothing was set, so a later success has nothing of its own to clear


def test_a_flag_refreshed_once_per_reconciler_round_stays_fresh(c, alice):
    # during an outage a waiting file's message fails (and refreshes the flag) when the reconciler
    # re-sends it, once per STUCK_AFTER_S, then dead-letters after the retry tiers; the window must
    # outlast that gap whatever the tiers are, or counting resumes mid-outage and files fail
    from giodat.domain import FileStatus

    rec = stuck_scan_file(c, alice)
    now = rec.updated_at
    for _ in range(c.settings.max_stage_attempts + 3):
        c.repo.mark_stage_down("scan", now, fresh_after=0.0)  # the re-sent message failed right away
        now += c.settings.stuck_after_s + 15  # next round: nothing refreshed it since
        c.reconciler.clock = lambda now=now: now
        c.reconciler.run_once()
    assert c.repo.get(rec.file_id).status == FileStatus.UPLOADED


def test_the_freshness_window_follows_stuck_after_s(c):
    assert stale_after_s(c.settings) == 2 * c.settings.stuck_after_s


# ------------------------------------------------------------------ the runner calls it
class Recorder:
    def __init__(self):
        self.events = []

    def ok(self):
        self.events.append("ok")

    def failing(self):
        self.events.append("failing")


@pytest.mark.parametrize("raises,expected", [(None, ["ok"]), (ConnectionError("blip"), ["failing"])])
def test_the_stage_runner_reports_success_and_transient_failure(c, raises, expected):
    from giodat.adapters.memory import MemoryConsumer
    from giodat.ports import Message

    def handler(value):
        if raises:
            raise raises

    rec = Recorder()
    runner = c.stage_runner("scan", consumer=MemoryConsumer(c.bus, []), quick_retries=2,
                            sleep=lambda s: None, watch=rec)  # failing() once per message, not per retry
    runner.handler = handler
    runner.process(Message(topic=c.settings.topics.uploaded, key="f", value={"file_id": "f"}))
    assert rec.events == expected


@pytest.mark.parametrize("raises,outcome", [(None, "ok"), (ConnectionError("blip"), "retry")])
def test_a_broken_watch_never_changes_what_happens_to_the_message(c, raises, outcome):
    # the watch is advice: a success stays a success, a failure still gets its retry
    from giodat.adapters.memory import MemoryConsumer
    from giodat.ports import Message

    class Broken:
        def ok(self):
            raise RuntimeError("watch broke")

        def failing(self):
            raise RuntimeError("watch broke")

    def handler(value):
        if raises:
            raise raises

    runner = c.stage_runner("scan", consumer=MemoryConsumer(c.bus, []), quick_retries=0,
                            sleep=lambda s: None, watch=Broken())
    runner.handler = handler
    assert runner.process(Message(topic=c.settings.topics.uploaded, key="f", value={"file_id": "f"})) == outcome


def test_a_permanent_error_is_not_an_outage(c):
    from giodat.adapters.memory import MemoryConsumer
    from giodat.domain import PermanentError
    from giodat.ports import Message

    def handler(value):
        raise PermanentError("this file is broken")

    rec = Recorder()
    runner = c.stage_runner("scan", consumer=MemoryConsumer(c.bus, []), quick_retries=0, watch=rec)
    runner.handler = handler
    runner.process(Message(topic=c.settings.topics.uploaded, key="f", value={"file_id": "f"}))
    assert rec.events == []


# ------------------------------------------------------------------ wiring: who pings what
@pytest.mark.parametrize("stage,deps", [("scan", {"storage", "clamav"}), ("extract", {"storage", "extractor"}),
                                        ("index", {"storage", "elasticsearch"})])
def test_each_pipeline_stage_watches_its_own_dependencies(c, stage, deps):
    assert set(c.stage_runner(stage).watch.pings) == deps


@pytest.mark.parametrize("stage,buckets", [("scan", ["untrusted_bucket"]), ("extract", ["clean_bucket"]),
                                           ("index", ["artifacts_bucket"])])
def test_each_stage_pings_storage_on_the_bucket_it_reads(c, stage, buckets):
    # its storage key reaches only its own buckets: a ping elsewhere would always "fail"
    asked = []
    c.store.ping = lambda timeout, b: asked.append(b)
    c.stage_runner(stage).watch.pings["storage"](1.0)
    assert asked == [getattr(c.settings, b) for b in buckets]


@pytest.mark.parametrize("stage", ["scan", "extract", "index"])
def test_a_stage_pings_only_buckets_its_own_storage_key_may_read(c, stage):
    # the ping is a HEAD on the bucket, which SeaweedFS (and S3) answer 403 without Read: a bucket the key may only
    # write would look down on every transient failure, and the stage's attempts would never count (invariant 2)
    import json
    from pathlib import Path

    import yaml
    root = Path(__file__).resolve().parents[2]
    env = yaml.safe_load((root / "docker-compose.yml").read_text())["services"][f"worker-{stage}"]["environment"]
    rights = {a for i in json.loads((root / "seaweedfs/s3.json").read_text())["identities"]
              if any(cr["accessKey"] == env["S3_ACCESS_KEY"] for cr in i["credentials"]) for a in i["actions"]}
    asked = []
    c.store.ping = lambda timeout, b: asked.append(b)
    c.stage_runner(stage).watch.pings["storage"](1.0)
    assert asked and [b for b in asked if f"Read:{b}" not in rights] == []


def test_the_deleter_and_the_acl_worker_watch_nothing(c):
    # their failures never fail a file
    assert c.stage_runner("deleter").watch is None and c.stage_runner("acl").watch is None


# ------------------------------------------------------------------ the counters respect it (commit 2)
def stuck_scan_file(c, user):
    from helpers import upload

    rec = upload(c, user, "a.txt", b"waiting behind an outage")  # uploaded; the scan never gets through
    c.relay.run_once()
    return c.repo.get(rec["file_id"])


def rounds(c, start, n, flag=None):
    """n reconciler rounds, each past STUCK_AFTER_S; `flag(now)` refreshes an outage flag first."""
    now = start
    for _ in range(n):
        now += c.settings.stuck_after_s + 1
        if flag:
            flag(now)
        c.reconciler.clock = lambda now=now: now
        c.reconciler.run_once()
    return now


def test_a_long_outage_never_fails_a_waiting_file(c, alice):
    from giodat.domain import FileStatus

    rec = stuck_scan_file(c, alice)
    sent = len(c.repo.fetch_outbox())
    rounds(c, rec.updated_at, c.settings.max_stage_attempts + 5,
           flag=lambda now: c.repo.mark_stage_down("scan", now - 10, fresh_after=0.0))  # ClamAV down all along
    after = c.repo.get(rec.file_id)
    assert after.status == FileStatus.UPLOADED and after.attempts == 0
    assert len(c.repo.fetch_outbox()) > sent  # still re-sent each round, in case it really was lost


def test_a_file_already_at_its_limit_doesnt_fail_during_an_outage_either(c, alice):
    from giodat.domain import FileStatus

    rec = stuck_scan_file(c, alice)
    c.repo.transition(rec.file_id, [FileStatus.UPLOADED], FileStatus.UPLOADED, version=rec.version,
                      attempts=c.settings.max_stage_attempts)
    rounds(c, rec.updated_at, 3, flag=lambda now: c.repo.mark_stage_down("scan", now - 10, fresh_after=0.0))
    assert c.repo.get(rec.file_id).status == FileStatus.UPLOADED


def test_counting_resumes_when_nobody_refreshes_the_flag(c, alice):
    # every scan worker is gone (nobody pings): that's the reconciler's main case, files must fail
    from giodat.domain import FileStatus

    rec = stuck_scan_file(c, alice)
    c.repo.mark_stage_down("scan", rec.updated_at, fresh_after=0.0)  # once, then never refreshed
    rounds(c, rec.updated_at, c.settings.max_stage_attempts + 3)  # stale after 2 x STUCK_AFTER_S
    assert c.repo.get(rec.file_id).status == FileStatus.FAILED


def test_an_outage_of_one_stage_doesnt_pause_the_others(c, alice):
    from giodat.domain import FileStatus

    rec = stuck_scan_file(c, alice)
    rounds(c, rec.updated_at, c.settings.max_stage_attempts + 1,
           flag=lambda now: c.repo.mark_stage_down("index", now - 10, fresh_after=0.0))  # index down, scan stuck
    assert c.repo.get(rec.file_id).status == FileStatus.FAILED


def test_while_kafka_is_down_no_stage_counts(c, alice):
    from giodat.domain import FileStatus

    rec = stuck_scan_file(c, alice)
    c.reconciler.kafka_ping = down
    rounds(c, rec.updated_at, c.settings.max_stage_attempts + 3)
    after = c.repo.get(rec.file_id)
    assert after.status == FileStatus.UPLOADED and after.attempts == 0


def test_a_dead_letter_during_an_outage_doesnt_count(c, alice):
    from giodat.domain import FileStatus

    rec = stuck_scan_file(c, alice)
    c.reconciler.clock = lambda: rec.updated_at + 1
    c.repo.mark_stage_down("scan", rec.updated_at, fresh_after=0.0)
    c.reconciler.count_dead_letter(FileStatus.UPLOADED, {"file_id": rec.file_id, "version": rec.version})
    assert c.repo.get(rec.file_id).attempts == 0
    c.repo.clear_stage_down("scan")
    c.reconciler.count_dead_letter(FileStatus.UPLOADED, {"file_id": rec.file_id, "version": rec.version})
    assert c.repo.get(rec.file_id).attempts == 1  # dependencies up: the file's own failure counts


def test_a_dead_letter_while_kafka_is_down_doesnt_count(c, alice):
    from giodat.domain import FileStatus

    rec = stuck_scan_file(c, alice)
    c.reconciler.kafka_ping = down
    c.reconciler.count_dead_letter(FileStatus.UPLOADED, {"file_id": rec.file_id, "version": rec.version})
    assert c.repo.get(rec.file_id).attempts == 0


def test_skipped_counting_is_logged_as_a_warning(c, alice, caplog):
    # Conventions: every skipped step counts and logs at warning level
    import logging

    from giodat.domain import FileStatus

    rec = stuck_scan_file(c, alice)
    c.repo.mark_stage_down("scan", rec.updated_at, fresh_after=0.0)
    with caplog.at_level(logging.WARNING, logger="giodat.finalizer"):
        c.reconciler.clock = lambda: rec.updated_at + 1
        c.reconciler.count_dead_letter(FileStatus.UPLOADED, {"file_id": rec.file_id, "version": rec.version})
        c.reconciler.clock = lambda: rec.updated_at + c.settings.stuck_after_s + 1
        c.reconciler.run_once()
    text = " ".join(r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)
    assert "dead letter" in text and "outage" in text


def test_kafka_is_pinged_only_when_some_file_waits(c):
    pinged = []
    c.reconciler.kafka_ping = lambda timeout: pinged.append(timeout)
    c.reconciler.clock = lambda: 10_000.0
    c.reconciler.run_once()  # nothing stale anywhere
    assert pinged == []


def test_a_storage_outage_doesnt_stop_the_round_or_its_stall_report(c, alice):
    # finalizing a pending upload raises while storage is down: the round must still walk the
    # stages, or StageStalled never fires during exactly that outage
    from helpers import init_body

    from giodat import metrics

    rec = stuck_scan_file(c, alice)
    c.uploads.init_upload(alice, init_body("pending.txt", b"never completed"), None)
    c.finalizer.finalize = lambda file_id, version=None: (_ for _ in ()).throw(ConnectionError("storage down"))
    c.reconciler.clock = lambda: rec.updated_at + max(c.settings.stuck_after_s, c.settings.reconcile_after_s) + 1
    c.reconciler.run_once()
    assert metrics.STAGE_STALLED.value(stage="scan") == 1


# ------------------------------------------------------------------ operators see it (commit 3)
def test_a_stage_with_files_waiting_and_nothing_moving_is_reported_stalled(c, alice):
    from giodat import metrics

    rec = stuck_scan_file(c, alice)
    c.reconciler.clock = lambda: rec.updated_at + c.settings.stuck_after_s + 1
    c.reconciler.run_once()
    assert metrics.STAGE_STALLED.value(stage="scan") == 1
    assert metrics.STAGE_STALLED.value(stage="index") == 0  # nothing waits there


def test_a_stage_working_through_a_backlog_is_not_stalled(c, alice):
    from helpers import upload

    from giodat import metrics

    rec = stuck_scan_file(c, alice)
    now = rec.updated_at + c.settings.stuck_after_s + 1
    other = upload(c, alice, "other.txt", b"another file the scan stage gets through")
    c.scan_stage.clock = lambda: now - 10  # the stage moved it on recently: a backlog, not a stall
    c.scan_stage.handle({"file_id": other["file_id"]})
    c.reconciler.clock = lambda: now
    c.reconciler.run_once()
    assert metrics.STAGE_STALLED.value(stage="scan") == 0


def test_a_stall_clears_once_nothing_waits(c, alice):
    from giodat import metrics

    rec = stuck_scan_file(c, alice)
    c.reconciler.clock = lambda: rec.updated_at + c.settings.stuck_after_s + 1
    c.reconciler.run_once()
    c.uploads.delete(alice, rec.file_id)
    c.reconciler.run_once()
    assert metrics.STAGE_STALLED.value(stage="scan") == 0


def test_an_outage_flag_is_reported_even_when_nothing_waits(c):
    # a ping that always fails (misconfigured) would keep the flag up while the stage works:
    # operators must see a long-lived flag, not only stalls (the StageOutageLong alert)
    from giodat import metrics

    c.reconciler.clock = lambda: 5000.0
    c.repo.mark_stage_down("extract", 4990.0, fresh_after=0.0)
    c.reconciler.run_once()
    assert metrics.STAGE_OUTAGE.value(stage="extract") == 1
    assert metrics.STAGE_OUTAGE.value(stage="scan") == 0
    c.repo.clear_stage_down("extract")
    c.reconciler.run_once()
    assert metrics.STAGE_OUTAGE.value(stage="extract") == 0


# ------------------------------------------------------------------ users see it (commit 4)
def test_a_file_waiting_past_stuck_after_s_is_reported_delayed(c, alice):
    # the wording lives in packages/shared (DELAYED_MESSAGE); the API only says `delayed: true`
    rec = stuck_scan_file(c, alice)
    c.uploads.clock = lambda: rec.created_at + c.settings.stuck_after_s + 1
    assert c.uploads.status(alice, rec.file_id)["delayed"] is True
    rows = c.uploads.list_files(alice)["files"]
    assert [r["delayed"] for r in rows if r["file_id"] == rec.file_id] == [True]
    assert c.uploads.batch_status(alice, [rec.file_id])["files"][0]["delayed"] is True


def test_a_file_within_stuck_after_s_is_not_delayed(c, alice):
    rec = stuck_scan_file(c, alice)
    c.uploads.clock = lambda: rec.created_at + c.settings.stuck_after_s - 1
    assert c.uploads.status(alice, rec.file_id)["delayed"] is False


def test_only_files_in_processing_are_ever_delayed(c, alice):
    # a pending upload is the user's own (still sending); a ready or failed one isn't waiting
    from helpers import drain, init_body, upload

    from giodat.adapters.memory import EICAR

    pending = c.uploads.init_upload(alice, init_body("p.txt", b"still being sent"), None)
    ready = upload(c, alice, "r.txt", b"done and indexed")
    failed = upload(c, alice, "f.txt", b"bad " + EICAR)
    drain(c)
    assert c.repo.get(failed["file_id"]).status.value == "rejected"
    c.uploads.clock = lambda: 10 ** 12  # far in the future
    for fid in (pending["file_id"], ready["file_id"], failed["file_id"]):
        assert c.uploads.status(alice, fid)["delayed"] is False


# ------------------------------------------------------------------ code-review follow-up of commit 3
def test_a_stall_is_reported_round_after_round_while_it_lasts(c, alice):
    # each round re-sends the stuck file (updated_at = now), so it isn't "stale" again for
    # STUCK_AFTER_S: the stall must be remembered across rounds, or StageStalled never fires
    from giodat import metrics

    rec = stuck_scan_file(c, alice)
    seen = []
    now = rec.updated_at + c.settings.stuck_after_s + 1
    for _ in range(4):
        c.reconciler.clock = lambda now=now: now
        c.reconciler.run_once()
        seen.append(metrics.STAGE_STALLED.value(stage="scan"))
        now += 15  # compose runs it every 15 s
    assert seen == [1, 1, 1, 1]


def test_a_remembered_stall_clears_when_the_stage_moves_again(c, alice):
    from helpers import upload

    from giodat import metrics

    rec = stuck_scan_file(c, alice)
    now = rec.updated_at + c.settings.stuck_after_s + 1
    c.reconciler.clock = lambda: now
    c.reconciler.run_once()
    assert metrics.STAGE_STALLED.value(stage="scan") == 1
    other = upload(c, alice, "moving.txt", b"the scan stage works again")
    c.scan_stage.clock = lambda: now + 5
    c.scan_stage.handle({"file_id": other["file_id"]})
    c.reconciler.clock = lambda: now + 15
    c.reconciler.run_once()
    assert metrics.STAGE_STALLED.value(stage="scan") == 0


def test_a_remembered_stall_clears_when_nothing_waits_any_more(c, alice):
    from giodat import metrics

    rec = stuck_scan_file(c, alice)
    now = rec.updated_at + c.settings.stuck_after_s + 1
    c.reconciler.clock = lambda: now
    c.reconciler.run_once()
    assert metrics.STAGE_STALLED.value(stage="scan") == 1
    c.uploads.delete(alice, rec.file_id)  # the only waiting file goes: nothing waits at the scan stage
    c.reconciler.clock = lambda: now + 15
    c.reconciler.run_once()
    assert metrics.STAGE_STALLED.value(stage="scan") == 0


def test_a_failed_finalize_is_counted(c, alice):
    # Conventions: every skipped step counts (and logs)
    from helpers import init_body

    from giodat import metrics

    before = metrics.RECONCILER_ACTIONS.value(action="finalize_error")
    resp = c.uploads.init_upload(alice, init_body("pending.txt", b"never completed"), None)
    c.finalizer.finalize = lambda file_id, version=None: (_ for _ in ()).throw(ConnectionError("storage down"))
    c.reconciler.clock = lambda: c.repo.get(resp["file_id"]).created_at + c.settings.reconcile_after_s + 1
    assert c.reconciler.run_once()["finalize_error"] == 1
    assert metrics.RECONCILER_ACTIONS.value(action="finalize_error") == before + 1
