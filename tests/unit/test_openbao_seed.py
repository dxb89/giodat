"""deploy/openbao/seed.py: where each credential lives in OpenBao."""
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("openbao_seed", ROOT / "deploy/openbao/seed.py")
assert spec and spec.loader
seed = importlib.util.module_from_spec(spec)
spec.loader.exec_module(seed)


def test_every_secret_the_chart_reads_is_a_field_the_seed_fills():
    # charts/secrets reads {key: <path>, property: <field>}, and monitoring.tf Grafana's (its own store); the seed must
    # fill exactly those
    import re
    chart = (ROOT / "deploy/terraform/charts/secrets/templates/secrets.yaml").read_text()
    tf = "".join(p.read_text() for p in sorted((ROOT / "deploy/terraform").glob("*.tf")))
    identities = [i["name"] for i in json.loads((ROOT / "seaweedfs/s3.json").read_text())["identities"]]
    es_users = [r.removeprefix("giodat_") for r in json.loads((ROOT / "es/roles.json").read_text())]
    layout = seed.layout(identities, es_users)
    literal = set(re.findall(r"key: ([\w-]+), property: ([\w-]+)\}", chart))   # fixed path and field
    literal |= set(re.findall(r'key = "([\w-]+)", property = "([\w-]+)"', tf))
    # llm.tf reads the chosen backend's key by name; Claude's key is the user's own (never generated)
    literal |= {("llm", "ollama_api_key")}
    # auth.tf reads each web app's client secret in a loop
    assert 'for app in ["web", "admin_web", "operator_web"]' in tf and 'key = "oidc", property = app' in tf
    literal |= {("oidc", app) for app in ("web", "admin_web", "operator_web")}
    assert '"anthropic_api_key"' in tf and "anthropic_api_key" not in seed.layout(["x"], ["y"])["llm"]
    assert literal <= {(p, f) for p, fields in layout.items() for f in fields}
    looped = {"storage", "elasticsearch", "web-auth"}         # read in loops: identities, es users, the three web apps
    assert {p for p, _ in literal} | looped == set(layout)
