"""deploy/release.py (`make release`): the next CalVer tag, the release notes, and what it refuses."""
import importlib.util
import subprocess
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("release", ROOT / "deploy/release.py")
assert spec and spec.loader
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


# ------------------------------------------------------------------ the version: vYYYY.MM.N (CalVer)
@pytest.mark.parametrize("tags,today,expected", [
    ([], date(2026, 11, 25), "v2026.11.0"),                                    # the first release
    (["v2026.11.0"], date(2026, 11, 26), "v2026.11.1"),                        # again this month
    (["v2026.11.0", "v2026.11.1", "v2026.11.10"], date(2026, 11, 30), "v2026.11.11"),   # numbers, not text
    (["v2026.11.4"], date(2026, 12, 1), "v2026.12.0"),                         # a new month starts over
    (["v2026.11.0", "lab-snapshot", "v1.0.0"], date(2026, 11, 25), "v2026.11.1"),   # other tags ignored
])
def test_the_next_version_is_this_months_next_number(tags, today, expected):
    assert release.next_version(tags, today) == expected


# ------------------------------------------------------------------ the notes
def test_the_notes_list_every_commit_since_the_last_release_newest_first():
    commits = [("b0bd40d", "Audit log: the actor filter finds an operator's actions"),
               ("5d41b87", "Artifacts move to their own bucket, step 2 of 3")]
    notes = release.notes("v2026.11.1", date(2026, 11, 25), commits)
    assert notes.splitlines()[0] == "## v2026.11.1 (2026-11-25)"
    assert "- Audit log: the actor filter finds an operator's actions (b0bd40d)" in notes
    assert notes.index("b0bd40d") < notes.index("5d41b87")


def test_a_changelog_gets_the_newest_release_on_top():
    old = release.HEADER + "\n## v2026.11.0 (2026-11-20)\n\n- x (1)\n"
    new = release.prepend("## v2026.11.1 (2026-11-25)\n\n- y (2)\n", old)
    assert new.index("v2026.11.1") < new.index("v2026.11.0") and new.startswith("# Changelog")
    assert release.prepend("## v2026.11.0 (2026-11-25)\n\n- y (2)\n", "").startswith("# Changelog")
    edited = "# Changelog\n\nOur notes (see ## below), reworded by hand.\n\n## v2026.11.0 (2026-11-20)\n\n- x (1)\n"
    new = release.prepend("## v2026.11.1 (2026-11-25)\n\n- y (2)\n", edited)
    assert new.count("# Changelog") == 1 and "v2026.11.0" in new and new.index("v2026.11.1") < new.index("v2026.11.0")
    assert "see ## below" not in new   # a "## " inside a line isn't a release heading


# ------------------------------------------------------------------ what it refuses (a throwaway repository)
def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    remote, work = tmp_path / "remote.git", tmp_path / "work"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    subprocess.run(["git", "clone", "-q", str(remote), str(work)], check=True, capture_output=True)
    git(work, "config", "user.email", "dev@example.test")
    git(work, "config", "user.name", "dev")
    git(work, "switch", "-q", "-c", "main")
    (work / "a.txt").write_text("a")
    git(work, "add", "a.txt")
    git(work, "commit", "-q", "-m", "First change")
    git(work, "push", "-q", "origin", "main")
    return work


def test_a_release_commits_the_changelog_and_tags_it(repo):
    out = release.cut(repo, date(2026, 11, 25))
    assert out["version"] == "v2026.11.0"
    assert git(repo, "describe", "--tags", "--exact-match") == "v2026.11.0"
    assert git(repo, "cat-file", "-t", "v2026.11.0") == "tag"                     # annotated
    assert "- First change (" in (repo / "CHANGELOG.md").read_text()
    tag = git(repo, "tag", "-l", "--format=%(contents)", "v2026.11.0")
    assert "## v2026.11.0 (2026-11-25)" in tag and "- First change (" in tag   # the heading kept (no # stripping)
    assert git(repo, "log", "-1", "--format=%s") == "Release v2026.11.0"
    assert "git push origin main v2026.11.0" in out["next"]
    # the next one lists only what came after
    git(repo, "push", "-q", "origin", "main", "v2026.11.0")
    (repo / "b.txt").write_text("b")
    git(repo, "add", "b.txt")
    git(repo, "commit", "-q", "-m", "Second change")
    git(repo, "push", "-q", "origin", "main")
    second = release.cut(repo, date(2026, 11, 26))
    tag = git(repo, "tag", "-l", "--format=%(contents)", second["version"])
    assert second["version"] == "v2026.11.1" and "Second change" in tag and "First change" not in tag


@pytest.mark.parametrize("spoil,reason", [
    (lambda r: (r / "a.txt").write_text("changed"), "uncommitted"),
    (lambda r: git(r, "switch", "-q", "-c", "topic"), "not on main"),
    (lambda r: ((r / "c.txt").write_text("c"), git(r, "add", "c.txt"), git(r, "commit", "-q", "-m", "local")),
     "not pushed"),
])
def test_a_release_is_refused_off_main_with_local_changes_or_unpushed_commits(repo, spoil, reason):
    spoil(repo)
    with pytest.raises(SystemExit, match=reason):
        release.cut(repo, date(2026, 11, 25))
    assert git(repo, "tag") == ""


def test_nothing_to_release_is_refused(repo):
    release.cut(repo, date(2026, 11, 25))
    git(repo, "push", "-q", "origin", "main", "v2026.11.0")
    with pytest.raises(SystemExit, match="nothing new"):
        release.cut(repo, date(2026, 11, 26))


def test_a_release_cut_on_another_clone_counts(repo, tmp_path):
    other = tmp_path / "other"
    remote = git(repo, "remote", "get-url", "origin")
    subprocess.run(["git", "clone", "-q", remote, str(other)], check=True, capture_output=True)
    for k, v in (("user.email", "dev@example.test"), ("user.name", "dev")):
        git(other, "config", k, v)
    first = release.cut(other, date(2026, 11, 25))
    git(other, "push", "-q", "origin", "main", first["version"])
    git(repo, "pull", "-q", "--ff-only", "origin", "main")   # main is current here, the tag only on the server
    (repo / "b.txt").write_text("b")
    git(repo, "add", "b.txt")
    git(repo, "commit", "-q", "-m", "Second change")
    git(repo, "push", "-q", "origin", "main")
    assert release.cut(repo, date(2026, 11, 26))["version"] == "v2026.11.1"
