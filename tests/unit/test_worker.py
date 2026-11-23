"""Stage worker retries: quick in-process retries, then delayed retry topics
(so one failing message never blocks its partition), then the DLQ."""
import pytest
from helpers import drain, upload

from giodat.adapters.memory import MemoryBus, MemoryConsumer
from giodat.config import RetryTier, Settings, parse_duration, parse_retry_tiers
from giodat.domain import FileStatus, PermanentError, User
from giodat.ports import Message
from giodat.worker import RETRY_KEY, PeriodicRunner, RetryRelay, StageRunner

TIERS = parse_retry_tiers("10s,1m,5m")
STAGES = {"in"}


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def runner(handler, quick_retries=2, tiers=TIERS, clock=None):
    bus = MemoryBus()
    sleeps = []
    clock = clock or Clock()
    r = StageRunner("t", MemoryConsumer(bus, ["in"]), handler, bus, "dlq", retry_tiers=tiers,
                    quick_retries=quick_retries, quick_backoff_s=0.2, sleep=sleeps.append, clock=clock)
    return r, bus, sleeps, clock


def retrier(bus, clock, tiers=TIERS):
    return RetryRelay(MemoryConsumer(bus, [t.topic for t in tiers], clock=clock), bus, STAGES, "dlq", clock=clock)


def always(exc):
    def handler(v):
        raise exc
    return handler


# ------------------------------------------------------------------ stage runner
def test_undecodable_kafka_message_goes_to_the_dlq(monkeypatch):
    import sys
    import types

    from giodat.adapters.kafka import KafkaConsumer

    class Raw:
        def value(self): return b"\xffnot json"
        def key(self): return b"f1"
        def error(self): return None
        def topic(self): return "in"
        def partition(self): return 0
        def offset(self): return 7

    class FakeConsumer:
        def __init__(self, conf): pass
        def subscribe(self, topics, **kw): pass
        def poll(self, timeout): return Raw()

    monkeypatch.setitem(sys.modules, "confluent_kafka", types.SimpleNamespace(Consumer=FakeConsumer))
    msg = KafkaConsumer("kafka:9092", "g", ["in"]).poll(0)
    assert msg is not None and msg.value == "\ufffdnot json"  # kept, as text
    r, bus, _, _ = runner(always(AssertionError("handler must not run")))
    assert r.process(msg) == "dlq"
    assert bus.messages("dlq")[0]["value"] == "\ufffdnot json"


def test_success_commits():
    seen = []
    r, bus, _, _ = runner(seen.append)
    bus.publish("in", "k", {"n": 1})
    assert r.run(max_messages=10) == 1
    assert seen == [{"n": 1}] and r.consumer.committed["in"] == 1


def test_blips_are_retried_in_process_briefly():
    calls = []

    def flaky(v):
        calls.append(v)
        if len(calls) < 3:
            raise ConnectionError("blip")
    r, bus, sleeps, _ = runner(flaky)
    assert r.process(Message("in", "k", {"n": 1})) == "ok"
    assert sleeps == [0.2, 0.4]  # bounded: never minutes
    assert bus.messages(TIERS[0].topic) == [] and bus.messages("dlq") == []


def test_persistent_failure_moves_to_first_retry_tier_and_commits():
    r, bus, sleeps, clock = runner(always(TimeoutError("es down")))
    bus.publish("in", "file-1", {"file_id": "f1", "trace_id": "tr1"})
    assert r.run(max_messages=10) == 1
    assert r.consumer.committed["in"] == 1  # the partition moved on

    [env] = bus.messages("files.retry.10s")
    assert env["source_topic"] == "in" and env["stage"] == "t"
    assert env["not_before"] == clock.t + 10
    meta = env["value"].pop(RETRY_KEY)
    assert env["value"] == {"file_id": "f1", "trace_id": "tr1"}  # trace continues after the retry
    assert meta["attempt"] == 1 and meta["calls"] == 3 and meta["first_failed_at"] == clock.t
    assert "es down" in meta["last_error"]
    assert bus.log["files.retry.10s"][0][0] == "file-1"  # same key: same partition as the original
    assert sleeps == [0.2, 0.4]
    assert bus.messages("dlq") == []


def test_one_failing_message_does_not_block_the_ones_behind_it():
    seen = []

    def handler(v):
        if v["n"] == 0:
            raise TimeoutError("this one file's extractor backend is down")
        seen.append(v["n"])
    r, bus, sleeps, _ = runner(handler)
    for n in range(4):
        bus.publish("in", "k", {"n": n})
    assert r.run(max_messages=10) == 4
    assert seen == [1, 2, 3]  # handled straight away, not after the retries
    assert sum(sleeps) < 1
    assert len(bus.messages("files.retry.10s")) == 1


def test_handler_never_sees_retry_bookkeeping():
    seen = []
    r, bus, _, _ = runner(seen.append)
    r.process(Message("in", "k", {"file_id": "f1", RETRY_KEY: {"attempt": 2, "calls": 6}}))
    assert seen == [{"file_id": "f1"}]


def test_permanent_errors_skip_all_retries():
    r, bus, sleeps, _ = runner(always(PermanentError("never works")))
    assert r.process(Message("in", "k", {"n": 1})) == "dlq"
    assert sleeps == [] and bus.messages(TIERS[0].topic) == []
    assert bus.messages("dlq")[0]["attempts"] == 1


def test_no_tiers_means_dlq_after_quick_retries():
    r, bus, _, _ = runner(always(TimeoutError("x")), tiers=())
    assert r.process(Message("in", "k", {"n": 1})) == "dlq"
    assert bus.messages("dlq")[0]["attempts"] == 3


# ------------------------------------------------------------------ retrier
def test_retrier_waits_until_due_then_sends_back_to_the_stage():
    clock = Clock()
    bus = MemoryBus()
    bus.publish("files.retry.10s", "file-1", {"source_topic": "in", "stage": "t", "not_before": clock.t + 10,
                                              "value": {"file_id": "f1", RETRY_KEY: {"attempt": 1, "calls": 3}}})
    rr = retrier(bus, clock)
    assert rr.run(max_messages=10) == 0  # not due: held, not committed, nothing published
    assert bus.messages("in") == [] and rr.consumer.committed["files.retry.10s"] == 0

    clock.t += 9.9
    assert rr.run(max_messages=10) == 0
    clock.t += 0.1
    assert rr.run(max_messages=10) == 1
    assert bus.messages("in") == [{"file_id": "f1", RETRY_KEY: {"attempt": 1, "calls": 3}}]
    assert bus.log["in"][0][0] == "file-1"
    assert rr.consumer.committed["files.retry.10s"] == 1


def test_a_long_tier_never_delays_a_short_one():
    clock = Clock()
    bus = MemoryBus()
    bus.publish("files.retry.5m", "a", {"source_topic": "in", "not_before": clock.t + 300, "value": {"n": "late"}})
    bus.publish("files.retry.10s", "b", {"source_topic": "in", "not_before": clock.t + 10, "value": {"n": "soon"}})
    rr = retrier(bus, clock)
    rr.run(max_messages=10)
    clock.t += 10
    rr.run(max_messages=10)
    assert bus.messages("in") == [{"n": "soon"}]  # the 5m message is held, not in the way
    clock.t += 290
    rr.run(max_messages=10)
    assert bus.messages("in") == [{"n": "soon"}, {"n": "late"}]


def test_retrier_only_routes_back_to_pipeline_topics():
    clock = Clock()
    bus = MemoryBus()
    bus.publish("files.retry.10s", "k", {"source_topic": "billing.charges", "not_before": 0, "value": {"x": 1}})
    bus.publish("files.retry.10s", "k", {"garbage": True})
    rr = retrier(bus, clock)
    assert rr.run(max_messages=10) == 2  # committed, so they don't loop
    assert "billing.charges" not in bus.log
    assert [m["error"] for m in bus.messages("dlq")] == ["invalid retry envelope"] * 2


# ------------------------------------------------------------------ the whole chain
def test_failure_walks_every_tier_with_its_delay_then_dead_letters():
    clock = Clock()
    r, bus, _, _ = runner(always(TimeoutError("down")), clock=clock)
    rr = retrier(bus, clock)
    bus.publish("in", "k", {"file_id": "f1"})
    start = clock.t

    r.run(max_messages=10)
    for tier in TIERS:  # each round: wait out the tier's delay, retry, fail again
        assert len(bus.messages(tier.topic)) == 1
        clock.t += tier.delay_s - 1
        assert rr.run(max_messages=10) == 0, f"released before {tier.label} elapsed"
        clock.t += 1
        assert rr.run(max_messages=10) == 1
        r.run(max_messages=10)

    [dead] = bus.messages("dlq")
    assert dead["attempts"] == 3 * (len(TIERS) + 1)  # 3 tries per round, 4 rounds
    assert dead["retry_tiers_used"] == 3 and dead["first_failed_at"] == start
    assert dead["value"] == {"file_id": "f1"}
    assert clock.t - start == sum(t.delay_s for t in TIERS)


def test_recovers_on_a_later_round():
    clock = Clock()
    state = {"down": True}
    seen = []

    def handler(v):
        if state["down"]:
            raise ConnectionError("down")
        seen.append(v)
    r, bus, _, _ = runner(handler, clock=clock)
    rr = retrier(bus, clock)
    bus.publish("in", "k", {"file_id": "f1"})
    r.run(max_messages=10)
    state["down"] = False  # the dependency comes back
    clock.t += 10
    rr.run(max_messages=10)
    r.run(max_messages=10)
    assert seen == [{"file_id": "f1"}] and bus.messages("dlq") == []


def test_pipeline_survives_an_elasticsearch_outage(c):
    """End to end in memory: indexing fails until 'ES' comes back; the file
    still ends up searchable via the retry tiers, with nothing dead-lettered."""
    alice = User("alice", "acme")
    real = c.index.bulk_index
    fails = {"n": 3}  # drain() has no quick retries: first try + two tiers fail, the third tier works

    def flaky(*a, **kw):
        if fails["n"] > 0:
            fails["n"] -= 1
            raise ConnectionError("es: 503")
        return real(*a, **kw)
    c.index.bulk_index = flaky
    fid = upload(c, alice, "notes.txt", b"retry topics keep the pipeline moving")["file_id"]
    drain(c)
    assert c.repo.get(fid).status == FileStatus.INDEXED
    assert c.bus.messages(c.settings.topics.dlq) == []
    assert [len(c.bus.messages(t.topic)) for t in c.settings.retry_tiers] == [1, 1, 1]


# ------------------------------------------------------------------ settings
@pytest.mark.parametrize("bad, match", [
    ({"llm_backend": "gpt"}, "LLM_BACKEND"),
    ({"billing_provider": "stripe"}, "BILLING_PROVIDER"),
    ({"llm_backend": "ollama", "ollama_url": "ollama:11434"}, "OLLAMA_URL"),
    ({"llm_backend": "ollama", "ollama_model": ""}, "OLLAMA_MODEL"),
    ({"llm_backend": "anthropic", "anthropic_api_key": ""}, "ANTHROPIC_API_KEY"),
    ({"ocr": "Tesseract"}, "OCR"),               # misspelt: silently no OCR before
    ({"log_format": "jsonl"}, "LOG_FORMAT"),     # silently plain-text logs before
    ({"es_refresh": "wait-for"}, "ES_REFRESH"),  # an error at the first write before
    ({"log_level": "info"}, "LOG_LEVEL"),        # only the long-running commands refused it before
    ({"audit_retention_s": 30 * 86400}, "AUDIT_RETENTION_S"),   # under the floor Postgres enforces
])
def test_an_unusable_setting_stops_the_process_at_start(bad, match):
    # at start, not later: an LLM setting at the first question (a 500), OCR silently off, a log level at setup
    with pytest.raises(ValueError, match=match):
        Settings(**bad)


@pytest.mark.parametrize("half", [{"es_username": "giodat-search"}, {"es_password": "x" * 32}])
def test_elasticsearch_credentials_come_as_a_pair(half):
    with pytest.raises(ValueError, match="ES_USERNAME and ES_PASSWORD"):
        Settings(**half)


@pytest.mark.parametrize("bad, match", [
    ({"kafka_security_protocol": "SSL_PLAIN"}, "KAFKA_SECURITY_PROTOCOL"),
    ({"kafka_security_protocol": "SASL_SSL"}, "KAFKA_USERNAME"),                      # SASL needs a user
    ({"kafka_username": "giodat-relay", "kafka_password": "x" * 32}, "KAFKA_SECURITY_PROTOCOL"),  # unused creds
    ({"kafka_ca_cert": "/nonexistent/ca.crt"}, "KAFKA_CA_CERT"),
])
def test_unusable_kafka_security_settings_stop_the_process_at_start(bad, match):
    with pytest.raises(ValueError, match=match):
        Settings(**bad)


def test_kafka_client_settings_carry_the_services_login_and_ca(tmp_path):
    ca = tmp_path / "ca.crt"
    ca.write_text("-----BEGIN CERTIFICATE-----\n")
    s = Settings(kafka_security_protocol="SASL_SSL", kafka_username="giodat-relay", kafka_password="pw" * 16,
                 kafka_ca_cert=str(ca))
    assert s.kafka_client_config() == {"security.protocol": "SASL_SSL", "sasl.mechanisms": "SCRAM-SHA-512",
                                       "sasl.username": "giodat-relay", "sasl.password": "pw" * 16,
                                       "ssl.ca.location": str(ca)}
    assert "pwpw" not in repr(s)
    assert Settings().kafka_client_config() == {"security.protocol": "PLAINTEXT"}   # compose, as before


def test_a_missing_elasticsearch_ca_file_stops_the_process_at_start():
    with pytest.raises(ValueError, match="ES_CA_CERT"):
        Settings(es_ca_cert="/nonexistent/ca.crt")


def test_the_elasticsearch_password_is_never_printed():
    s = Settings(es_username="giodat-search", es_password="hunter2-but-longer")
    assert "hunter2" not in repr(s) and "giodat-search" in repr(s)


def test_retry_settings_parsing_and_validation():
    assert [(t.topic, t.delay_s) for t in parse_retry_tiers("30s, 2m,1h")] == [
        ("files.retry.30s", 30), ("files.retry.2m", 120), ("files.retry.1h", 3600)]
    assert parse_retry_tiers("") == ()
    assert parse_duration("45") == 45
    with pytest.raises(ValueError, match="shorter"):
        parse_retry_tiers("2m,30s")
    with pytest.raises(ValueError):
        parse_retry_tiers("30s;drop table")
    with pytest.raises(ValueError, match="STUCK_AFTER_S"):  # would race the reconciler
        Settings(retry_tiers=parse_retry_tiers("5m,10m"), stuck_after_s=900)
    with pytest.raises(ValueError, match="partition"):
        Settings(quick_retries=8, quick_backoff_s=1)
    with pytest.raises(ValueError, match="distinct"):
        Settings(retry_tiers=(RetryTier("1m", 60), RetryTier("1m", 60)))
    with pytest.raises(ValueError, match="OCR_BUDGET_S"):  # a long scan would be redelivered / marked stuck
        Settings(ocr_budget_s=900)
    with pytest.raises(ValueError, match="OCR_BUDGET_S"):
        Settings(stuck_after_s=300, retry_tiers=parse_retry_tiers("10s,1m"))  # default budget too long for it
    with pytest.raises(ValueError, match="EMBED_BUDGET_S"):  # a huge file would be handed out again, forever
        Settings(embed_budget_s=900)
    Settings()  # the defaults are consistent


def test_retry_tiers_from_env(monkeypatch):
    monkeypatch.setenv("RETRY_TIERS", "10s,1m")
    monkeypatch.setenv("QUICK_RETRIES", "1")
    s = Settings.from_env()
    assert [t.label for t in s.retry_tiers] == ["10s", "1m"] and s.quick_retries == 1


# ------------------------------------------------------------------ periodic jobs
def test_periodic_runner_survives_errors():
    calls = []

    def job():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("first tick fails")
        return {"ok": 1}
    PeriodicRunner("j", job, 0, sleep=lambda s: None).run(iterations=3)
    assert len(calls) == 3


def test_a_periodic_job_exports_its_last_success_and_a_failing_run_leaves_it_behind():
    # a job that is up but fails every run must show (CLAUDE.md, Conventions: Metrics): the series exists from the
    # start (an alert needs a first sample) and moves only on a run that succeeded
    from giodat import metrics
    now = iter([100.0, 160.0])
    outcomes = iter([RuntimeError("down"), {"ok": 1}, RuntimeError("down")])

    def job():
        o = next(outcomes)
        if isinstance(o, Exception):
            raise o
        return o
    seen = []
    runner = PeriodicRunner("reconciler", job, 0, clock=lambda: next(now),
                            sleep=lambda s: seen.append(metrics.PERIODIC_LAST_SUCCESS.value(task="reconciler")))
    runner.run(iterations=3)
    assert seen == [100.0, 160.0, 160.0]   # the start's sample through a failed run; ok at 160; failed: unchanged


def test_the_process_settings_come_from_the_environment_like_every_other(monkeypatch):
    # once read where they were used (bootstrap, __main__), unseen by the README check
    env = {"OCR": "tesseract", "LOG_FORMAT": "text", "LOG_LEVEL": "DEBUG", "ES_REFRESH": "wait_for",
           "METRICS_PORT": "9200", "MIGRATIONS_DIR": "/srv/migrations"}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    s = Settings.from_env()
    assert (s.ocr, s.log_format, s.log_level, s.es_refresh, s.metrics_port, s.migrations_dir) == \
        ("tesseract", "text", "DEBUG", "wait_for", 9200, "/srv/migrations")
