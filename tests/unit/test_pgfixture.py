"""The test Postgres's provisioning (tests/pgfixture.py): an environment without one skips the tests that need it
(fails them when GIODAT_REQUIRE_POSTGRES=1), it never errors."""
import pgfixture
import pytest


@pytest.fixture
def no_docker_daemon(monkeypatch, tmp_path):
    pytest.importorskip("testcontainers.postgres")
    monkeypatch.setenv("DOCKER_HOST", f"unix://{tmp_path}/no-daemon.sock")


def test_a_docker_daemon_that_does_not_answer_skips_the_postgres_tests(no_docker_daemon, monkeypatch):
    monkeypatch.setattr(pgfixture, "REQUIRED", False)
    with pytest.raises(pytest.skip.Exception, match="Docker"):
        next(pgfixture._from_docker())


def test_a_docker_daemon_that_does_not_answer_fails_them_when_postgres_is_required(no_docker_daemon, monkeypatch):
    monkeypatch.setattr(pgfixture, "REQUIRED", True)
    with pytest.raises(pytest.fail.Exception, match="Docker"):
        next(pgfixture._from_docker())
