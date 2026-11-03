"""Static checks on docker-compose.yml + seaweedfs/s3.json: each service gets only the
credentials it needs (design review #1), so a compromised worker can't mint tokens,
use the LLM key, or read buckets it has no business in."""
import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]
IDENTITIES = {i["credentials"][0]["accessKey"]: set(i["actions"])
              for i in json.loads((ROOT / "seaweedfs/s3.json").read_text())["identities"]}
APP = {name: svc["environment"] for name, svc in COMPOSE.items() if "DATABASE_URL" in (svc.get("environment") or {})}
API = {"api", "api-internal"}


def test_only_the_api_holds_the_token_secret_and_the_llm_key():
    assert API <= set(APP)
    for name, env in APP.items():
        for secret in ("JWT_SECRET", "ANTHROPIC_API_KEY"):
            assert (secret in env) == (name in API), f"{name}: {secret}"


def test_services_use_the_restricted_database_role():
    for name, env in APP.items():
        user = env["DATABASE_URL"].split("//")[1].split(":")[0]
        assert user == ("postgres" if name == "migrate" else "searchsvc"), name


def test_storage_keys_are_scoped_per_service():
    keys = {name: env["S3_ACCESS_KEY"] for name, env in APP.items()}
    assert "devkey" not in keys.values()  # the setup identity (Admin) is for init-buckets only
    for name, key in keys.items():
        assert key == "" or key in IDENTITIES, f"{name}: unknown key {key}"
        assert key == "" or "Admin" not in IDENTITIES[key], name
    # the worker that opens hostile files can only touch the clean bucket
    assert IDENTITIES[keys["worker-extract"]] == {"Read:uploads-clean", "Write:uploads-clean"}
    assert keys["worker-relay"] == keys["worker-retrier"] == keys["worker-acl"] == ""


def test_the_extractor_that_opens_hostile_files_is_isolated():
    ex = COMPOSE["extractor"]
    assert ex["network_mode"] == "none"
    assert not ex.get("environment")  # no database, storage or token credentials
    assert ex["read_only"] is True and ex["cap_drop"] == ["ALL"]
    worker = COMPOSE["worker-extract"]
    assert worker["environment"]["EXTRACT_SOCKET"].startswith("/run/extract/")  # parsing never runs in the worker
    assert "extract-sock:/run/extract" in ex["volumes"] and "extract-sock:/run/extract" in worker["volumes"]


def test_init_es_never_touches_an_existing_alias():
    # compose re-runs one-shot services on every `up` / `run`: after `reindex --swap`, re-adding
    # chunks-v1 put two indexes behind `chunks`, and every write to it failed (2026-11-03)
    script = COMPOSE["init-es"]["command"][0]
    assert script.index("_alias/chunks") < script.index("-X PUT") and "exit 0" in script
