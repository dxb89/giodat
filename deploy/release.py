"""`make release`: cut a release of main (docs/STATUS.md "Production readiness" 5; README "Releasing").

A release is an annotated git tag, vYYYY.MM.N (CalVer: this month's next number, from 0), on a commit that adds its
notes to CHANGELOG.md: one line per commit since the previous release, newest first. Nothing leaves this machine:
it prints the push for whoever releases to run after reading it. Refused off main, with uncommitted changes, with
main ahead of or behind origin/main, or with nothing new since the last release.

  python3 deploy/release.py            (make release)
"""
from __future__ import annotations

import re
import subprocess
import sys
from datetime import date, datetime, timezone
from pathlib import Path

TAG = re.compile(r"^v(\d{4})\.(\d{2})\.(\d+)$")
HEADER = "# Changelog\n\nWhat each release changed (`make release` writes it; README \"Releasing\").\n"


def next_version(tags: list[str], today: date) -> str:
    """This month's next release number: v2026.11.0, v2026.11.1, ... (other tags ignored)."""
    month = f"{today.year:04d}.{today.month:02d}"
    used = [int(m[3]) for t in tags if (m := TAG.match(t)) and f"{m[1]}.{m[2]}" == month]
    return f"v{month}.{max(used) + 1 if used else 0}"


def _number(tag: str) -> tuple[int, int, int]:
    m = TAG.match(tag)
    return (int(m[1]), int(m[2]), int(m[3])) if m else (0, 0, -1)


def notes(version: str, today: date, commits: list[tuple[str, str]]) -> str:
    """The release's section: its version and date, then one line per commit (newest first)."""
    lines = [f"- {subject} ({sha})" for sha, subject in commits]
    return f"## {version} ({today.isoformat()})\n\n" + "\n".join(lines) + "\n"


def prepend(section: str, changelog: str) -> str:
    """The changelog with `section` as its newest release, under the header (a header edited by hand is replaced:
    everything from the first release heading on is kept)."""
    first = re.search(r"^## ", changelog, re.M)   # a release heading starts a line
    body = changelog[first.start():] if first else ""
    return HEADER + "\n" + section + ("\n" + body.lstrip("\n") if body.strip() else "")


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if done.returncode:
        raise SystemExit(f"git {' '.join(args)}: {done.stderr.strip()}")
    return done.stdout.strip()


def cut(repo: Path, today: date) -> dict:
    if _git(repo, "branch", "--show-current") != "main":
        raise SystemExit("not on main: releases are cut from main")
    if _git(repo, "status", "--porcelain"):
        raise SystemExit("uncommitted changes: commit or stash them first")
    _git(repo, "fetch", "-q", "--tags", "origin", "main")   # tags too: a release cut on another clone counts
    if _git(repo, "rev-parse", "HEAD") != _git(repo, "rev-parse", "origin/main"):
        raise SystemExit("main not pushed (or behind origin/main): a release is what everyone can fetch")
    tags = _git(repo, "tag", "-l", "v*").split()   # every tag: a version is never reused
    released = [t for t in _git(repo, "tag", "-l", "v*", "--merged", "origin/main").split() if TAG.match(t)]
    last = max(released, key=_number) if released else None
    log = _git(repo, "log", "--format=%h%x09%s", f"{last}..HEAD" if last else "HEAD")
    commits = [(sha, subject) for sha, _, subject in (line.partition("\t") for line in log.splitlines() if line)]
    if not commits:
        raise SystemExit(f"nothing new since {last}")
    version = next_version(tags, today)
    section = notes(version, today, commits)
    path = repo / "CHANGELOG.md"
    path.write_text(prepend(section, path.read_text() if path.exists() else ""))
    _git(repo, "add", "CHANGELOG.md")
    try:   # the tree was clean: undoing this run's change destroys nothing else
        _git(repo, "commit", "-q", "-m", f"Release {version}", "-m", section)
    except SystemExit:
        _git(repo, "reset", "-q", "--hard", "HEAD")
        raise
    try:   # verbatim: git strips lines starting with "#" (the notes' heading) from tag messages by default
        _git(repo, "tag", "-a", version, "--cleanup=verbatim", "-m", f"Giodat {version}\n\n{section}")
    except SystemExit:
        _git(repo, "reset", "-q", "--hard", "HEAD~1")   # no release commit without its tag
        raise
    return {"version": version, "commits": len(commits), "previous": last,
            "next": f"read it (git show {version}), then push it: git push origin main {version}"}


if __name__ == "__main__":  # pragma: no cover - the git calls are tested through cut() on a throwaway repository
    out = cut(Path(__file__).resolve().parents[1], datetime.now(timezone.utc).date())
    print(f"{out['version']}: {out['commits']} commits since {out['previous'] or 'the start'}")
    print(out["next"])
    sys.exit(0)
