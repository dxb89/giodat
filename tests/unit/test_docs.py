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
