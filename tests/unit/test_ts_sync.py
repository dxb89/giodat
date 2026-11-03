"""Rules both the Python API and the TypeScript apps hold, which two languages can't share as one
definition (CLAUDE.md "Design principles": keep both, test that they agree)."""
import re
from pathlib import Path

from searchsvc.domain import ALLOWED_TYPES, ReasonCode

UPLOAD = Path(__file__).resolve().parents[2] / "packages/shared/src/upload"


def test_every_reason_code_has_a_message_in_the_apps():
    # reason_code (not reason) drives what users read (invariant 13): a code without a message
    # shows them a generic one
    body = (UPLOAD / "errors.ts").read_text().split("REASON_MESSAGES", 1)[1].split("};", 1)[0]
    assert set(re.findall(r"^\s+([a-z_]+):", body, re.M)) == set(ReasonCode.ALL)


def test_the_browser_allows_exactly_the_types_the_api_allows():
    # a type allowed on one side only is refused in the browser, or rejected by the API after upload
    body = (UPLOAD / "validate.ts").read_text().split("ALLOWED_TYPES", 1)[1].split("};", 1)[0]
    pairs = re.findall(r'"(\.[a-z]+)":\s*"([^"]+)"', body)  # TS maps extension -> type
    assert pairs, "couldn't read ALLOWED_TYPES from validate.ts"
    ts_types: dict[str, set[str]] = {}
    for ext, mime in pairs:
        ts_types.setdefault(mime, set()).add(ext)
    assert ts_types == {m: set(e) for m, e in ALLOWED_TYPES.items()}
