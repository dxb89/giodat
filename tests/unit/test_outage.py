"""Telling an outage from a lost message: a stage worker that hits a transient failure asks
its own dependencies whether they're up, and records "stage S: dependency down" while one
isn't. The reconciler doesn't count attempts for a stage in an outage (STATUS: outages)."""
import pytest

from searchsvc.outage import STALE_AFTER_S, OutageWatch


def down(timeout):
    raise ConnectionError("not answering")


def up(timeout):
    return None


# ------------------------------------------------------------------ the flag (both repositories)
def test_an_outage_flag_keeps_its_start_and_is_fresh_while_refreshed(c):
    c.repo.mark_stage_down("scan", now=100.0)
    c.repo.mark_stage_down("scan", now=160.0)  # still down: refreshed, the start stays
    assert c.repo.stage_down_since("scan", fresh_after=150.0) == 100.0
    assert c.repo.stage_down_since("scan", fresh_after=161.0) is None  # nobody refreshed it since
    assert c.repo.stage_down_since("index", fresh_after=0.0) is None
    c.repo.clear_stage_down("scan")
    assert c.repo.stage_down_since("scan", fresh_after=0.0) is None
    c.repo.clear_stage_down("scan")  # clearing twice is fine


# ------------------------------------------------------------------ the watch
def watch(c, pings, now=1000.0):
    return OutageWatch("scan", c.repo, pings, clock=lambda: now)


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
    c.repo.mark_stage_down("scan", now=1000.0)
    calls = []
    real = c.repo.clear_stage_down
    c.repo.clear_stage_down = lambda stage: (calls.append(stage), real(stage))
    watch(c, {"clamav": up}).ok()
    assert calls == [] and c.repo.stage_down_since("scan", fresh_after=0.0) == 1000.0


def test_a_broken_flag_store_never_breaks_message_handling(c):
    def boom(stage, now):
        raise RuntimeError("database away")

    c.repo.mark_stage_down = boom
    watch(c, {"clamav": down}).failing()  # logged, not raised


def test_the_freshness_window_is_five_minutes():
    assert STALE_AFTER_S == 300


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
    from searchsvc.adapters.memory import MemoryConsumer
    from searchsvc.ports import Message

    def handler(value):
        if raises:
            raise raises

    rec = Recorder()
    runner = c.stage_runner("scan", consumer=MemoryConsumer(c.bus, []), quick_retries=0,
                            sleep=lambda s: None, watch=rec)
    runner.handler = handler
    runner.process(Message(topic=c.settings.topics.uploaded, key="f", value={"file_id": "f"}))
    assert rec.events == expected


def test_a_permanent_error_is_not_an_outage(c):
    from searchsvc.adapters.memory import MemoryConsumer
    from searchsvc.domain import PermanentError
    from searchsvc.ports import Message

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


def test_the_deleter_and_the_acl_worker_watch_nothing(c):
    # their failures never fail a file
    assert c.stage_runner("deleter").watch is None and c.stage_runner("acl").watch is None
