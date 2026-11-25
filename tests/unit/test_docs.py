"""The docs keep up with the code (CLAUDE.md Conventions: "Config: add to Settings + Settings.from_env(); document
in README")."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_every_setting_is_documented_in_the_readme():
    # a setting nobody can find is a setting nobody sets right: every variable Settings.from_env() reads
    names = set(re.findall(r'_env(?:_int|_bool|_list)?\("([A-Z0-9_]+)"', (ROOT / "giodat/config.py").read_text()))
    assert len(names) > 50  # the pattern still finds them
    readme = (ROOT / "README.md").read_text()
    assert sorted(n for n in names if f"`{n}`" not in readme) == []


def test_the_adr_index_matches_every_record():
    # the index repeats each record's title, date and status: a superseded decision must change both, or readers of
    # the index see a decision as current that its own record says was replaced
    adr = ROOT / "docs/adr"
    index = (adr / "README.md").read_text()
    found = re.findall(r"^\| (\d+) \| \[(.+)\]\((\S+)\) \| (\S+) \| (.+) \|$", index, flags=re.M)
    rows = {m[2]: m for m in found}
    assert len(rows) == len(found), "a record listed twice in the index"
    records = sorted(adr.glob("[0-9][0-9][0-9][0-9]-*.md"))
    assert len(records) > 60  # the pattern still finds them
    assert sorted(rows) == sorted(r.name for r in records)
    for record in records:
        head = re.match(r"# (\d+)\. (.+)\n\n- Date: (\S+)\n- Status: (.+)\n", record.read_text())
        assert head, f"{record.name}: no '# N. Title', '- Date:', '- Status:' header"
        n, title, date, status = head.groups()
        assert record.name.startswith(f"{int(n):04d}-"), record.name
        # the index writes a title's | as / (a | would end the table cell)
        assert rows[record.name] == (n, title.replace("|", "/"), record.name, date, status), record.name


def _anchor(heading: str) -> str:
    """GitHub's anchor for a Markdown heading: lower case, punctuation dropped, spaces to hyphens."""
    import re
    return re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")


def test_every_alert_points_to_a_runbook_section_that_exists():
    # an alert without a runbook is a page nobody knows how to answer (docs/STATUS.md, production readiness 3):
    # each rule's runbook_url names a heading of docs/RUNBOOK.md
    import re

    import yaml
    runbook = (ROOT / "docs/RUNBOOK.md").read_text()
    anchors = {_anchor(h) for h in re.findall(r"^#{2,3} (.+)$", runbook, re.M)}
    rules = [r for g in yaml.safe_load((ROOT / "observability/alerts.yml").read_text())["groups"]
             for r in g["rules"] if "alert" in r]
    assert rules
    for r in rules:
        url = r.get("annotations", {}).get("runbook_url", "")
        assert url.startswith("docs/RUNBOOK.md#"), f"{r['alert']}: no runbook_url"
        assert url.split("#", 1)[1] in anchors, f"{r['alert']}: {url} names no RUNBOOK heading"
