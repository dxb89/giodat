"""The docs keep up with the code (CLAUDE.md Conventions: "Config: add to Settings + Settings.from_env(); document
in README")."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_every_setting_is_documented_in_the_readme():
    # a setting nobody can find is a setting nobody sets right: every variable Settings.from_env() reads
    names = set(re.findall(r'_env(?:_int|_bool|_list)?\("([A-Z0-9_]+)"', (ROOT / "searchsvc/config.py").read_text()))
    assert len(names) > 50  # the pattern still finds them
    readme = (ROOT / "README.md").read_text()
    assert sorted(n for n in names if f"`{n}`" not in readme) == []
