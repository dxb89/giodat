"""Fill OpenBao with the lab's credentials, once (DESIGN_LOG 42): every field that isn't there yet gets the value from
the old ~/.config/giodat/lab.env (the TF_VAR_* the cluster runs with, so nothing has to change in Postgres or SeaweedFS)
or, without one, a new random value. Existing values are never overwritten: rotating is `bao kv patch` (RUNBOOK).
Values go to OpenBao on stdin, never on a command line.

    . ~/.config/giodat/openbao/env && python3 deploy/openbao/seed.py
"""
from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONTAINER = "giodat-openbao-openbao-1"


def layout(identities: list[str], es_users: list[str]) -> dict[str, list[str]]:
    """OpenBao path -> fields: the one map of where each credential lives (charts/secrets reads the same paths)."""
    return {
        "postgres": ["owner_password", "app_password"],
        "api-auth": ["jwt-secret"],
        "web-auth": ["web", "admin_web", "operator_web"],
        "storage": [*identities, "pgbackup"],
        "elasticsearch": es_users,
    }


def from_lab_env(env: dict[str, str]) -> dict[str, dict[str, str]]:
    """The old TF_VAR_* values, by OpenBao path and field (what the cluster runs with today)."""
    out: dict[str, dict[str, str]] = {p: {} for p in ("postgres", "api-auth", "web-auth", "storage", "elasticsearch")}
    pairs = [("postgres", "owner_password", "TF_VAR_postgres_password"),
             ("postgres", "app_password", "TF_VAR_app_db_password"),
             ("api-auth", "jwt-secret", "TF_VAR_jwt_secret"),
             ("storage", "pgbackup", "TF_VAR_pg_backup_secret_key")]
    for path, field, var in pairs:
        if env.get(var):
            out[path][field] = env[var]
    for path, var in (("web-auth", "TF_VAR_web_auth_secrets"), ("storage", "TF_VAR_storage_secret_keys"),
                      ("elasticsearch", "TF_VAR_es_passwords")):
        if env.get(var):
            out[path].update(json.loads(env[var]))
    return out


def read_env_file(path: Path) -> dict[str, str]:
    env = {}
    for line in path.read_text().splitlines() if path.exists() else []:
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip("'")
    return env


def bao(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:  # pragma: no cover - I/O
    # the token is passed by name (-e BAO_TOKEN): its value never appears on a command line
    return subprocess.run(["docker", "exec", "-i", "-e", "BAO_TOKEN", CONTAINER, "bao", *args],
                          input=stdin, text=True, capture_output=True, check=False)


def main() -> None:  # pragma: no cover - I/O against OpenBao; layout() and from_lab_env() are tested
    if not os.environ.get("BAO_TOKEN"):
        sys.exit("BAO_TOKEN not set: . ~/.config/giodat/openbao/env")
    identities = [i["name"] for i in json.loads((ROOT / "seaweedfs/s3.json").read_text())["identities"]]
    es_users = [r.removeprefix("giodat_") for r in json.loads((ROOT / "es/roles.json").read_text())]
    old = from_lab_env(read_env_file(Path.home() / ".config/giodat/lab.env"))
    for path, fields in layout(identities, es_users).items():
        got = bao("kv", "get", "-mount=giodat", "-format=json", path)
        if got.returncode != 0 and "No value found" not in got.stderr + got.stdout:
            # sealed, unreachable, refused: not "missing" (a put now would replace the live credentials)
            sys.exit(f"{path}: can't read it ({(got.stderr or got.stdout).strip()})")
        current = json.loads(got.stdout)["data"]["data"] if got.returncode == 0 else {}
        missing = {f: old[path].get(f) or secrets.token_hex(24) for f in fields if f not in current}
        if not missing:
            print(f"{path}: complete")
            continue
        # a new path: put with -cas=0 (only if it still doesn't exist); an existing one: patch the missing fields only
        args = ("patch",) if current else ("put", "-cas=0")
        done = bao("kv", *args, "-mount=giodat", path, "-", stdin=json.dumps(missing))
        if done.returncode != 0:
            sys.exit(f"{path}: {done.stderr.strip()}")
        imported = sorted(f for f in missing if old[path].get(f))
        print(f"{path}: {len(missing)} set ({len(imported)} from lab.env, {len(missing) - len(imported)} new)")


if __name__ == "__main__":
    main()
