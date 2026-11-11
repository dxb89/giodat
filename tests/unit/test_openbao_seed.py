"""deploy/openbao/seed.py: where each credential lives in OpenBao, and the import from the old lab.env."""
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("openbao_seed", ROOT / "deploy/openbao/seed.py")
assert spec and spec.loader
seed = importlib.util.module_from_spec(spec)
spec.loader.exec_module(seed)


def test_every_secret_the_chart_reads_is_a_field_the_seed_fills():
    # charts/secrets reads {key: <path>, property: <field>}; the seed must fill exactly those
    import re
    chart = (ROOT / "deploy/terraform/charts/secrets/templates/secrets.yaml").read_text()
    identities = [i["name"] for i in json.loads((ROOT / "seaweedfs/s3.json").read_text())["identities"]]
    es_users = [r.removeprefix("giodat_") for r in json.loads((ROOT / "es/roles.json").read_text())]
    layout = seed.layout(identities, es_users)
    literal = set(re.findall(r"key: ([\w-]+), property: ([\w-]+)\}", chart))   # fixed path and field
    assert literal <= {(p, f) for p, fields in layout.items() for f in fields}
    looped = {"storage", "elasticsearch", "web-auth"}         # read in loops: identities, es users, the three web apps
    assert {p for p, _ in literal} | looped == set(layout)


def test_the_old_lab_env_values_are_imported_where_the_chart_reads_them():
    env = {"TF_VAR_postgres_password": "o" * 48, "TF_VAR_app_db_password": "a" * 48, "TF_VAR_jwt_secret": "j" * 48,
           "TF_VAR_web_auth_secrets": json.dumps({"web": "w", "admin_web": "aw", "operator_web": "ow"}),
           "TF_VAR_storage_secret_keys": json.dumps({"api": "k"}), "TF_VAR_es_passwords": json.dumps({"search": "s"}),
           "TF_VAR_pg_backup_secret_key": "b" * 48}
    got = seed.from_lab_env(env)
    assert got["postgres"] == {"owner_password": "o" * 48, "app_password": "a" * 48}
    assert got["api-auth"] == {"jwt-secret": "j" * 48} and got["web-auth"]["admin_web"] == "aw"
    assert got["storage"] == {"api": "k", "pgbackup": "b" * 48} and got["elasticsearch"] == {"search": "s"}
    assert seed.from_lab_env({}) == {p: {} for p in got}      # nothing to import: everything new
