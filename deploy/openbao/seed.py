"""Fill OpenBao with the lab's credentials, once (ADR 42): every field that isn't there yet gets a new random
value. Existing values are never overwritten: rotating is `bao kv patch` (RUNBOOK).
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
        "postgres": ["owner_password", "app_password", "schema_owner_password"],  # superuser, giodat, giodat_owner
        "api-auth": ["jwt-secret"],
        "web-auth": ["web", "admin_web", "operator_web"],
        "storage": identities,
        "elasticsearch": es_users,
        "redis": ["password"],
        "pgbackups": ["cnpg"],  # CNPG's key at the backups store (deploy/pgbackups/setup.sh puts it there first)
        "grafana": ["admin_password"],  # monitoring.tf: Grafana's admin
        "oidc": ["web", "admin_web", "operator_web"],  # auth.tf: each web app's client secret at the IdP
        "llm": ["ollama_api_key"],  # deploy/llm's gateway (its setup.sh makes it too); anthropic_api_key is yours
    }


def bao(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:  # pragma: no cover - I/O
    # the token is passed by name (-e BAO_TOKEN): its value never appears on a command line
    return subprocess.run(["docker", "exec", "-i", "-e", "BAO_TOKEN", CONTAINER, "bao", *args],
                          input=stdin, text=True, capture_output=True, check=False)


def main() -> None:  # pragma: no cover - I/O against OpenBao; layout() is tested
    if not os.environ.get("BAO_TOKEN"):
        sys.exit("BAO_TOKEN not set: . ~/.config/giodat/openbao/env")
    identities = [i["name"] for i in json.loads((ROOT / "seaweedfs/s3.json").read_text())["identities"]]
    es_users = [r.removeprefix("giodat_") for r in json.loads((ROOT / "es/roles.json").read_text())]
    for path, fields in layout(identities, es_users).items():
        got = bao("kv", "get", "-mount=giodat", "-format=json", path)
        if got.returncode != 0 and "No value found" not in got.stderr + got.stdout:
            # sealed, unreachable, refused: not "missing" (a put now would replace the live credentials)
            sys.exit(f"{path}: can't read it ({(got.stderr or got.stdout).strip()})")
        current = json.loads(got.stdout)["data"]["data"] if got.returncode == 0 else {}
        missing = {f: secrets.token_hex(24) for f in fields if f not in current}
        if not missing:
            print(f"{path}: complete")
            continue
        # a new path: put with -cas=0 (only if it still doesn't exist); an existing one: patch the missing fields only
        args = ("patch",) if current else ("put", "-cas=0")
        done = bao("kv", *args, "-mount=giodat", path, "-", stdin=json.dumps(missing))
        if done.returncode != 0:
            sys.exit(f"{path}: {done.stderr.strip()}")
        print(f"{path}: {len(missing)} new")


if __name__ == "__main__":
    main()
