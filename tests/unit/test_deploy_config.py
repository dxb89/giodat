"""Checks on the deploy config (compose files, seaweedfs/s3.json, the ES mapping, lifecycle and alert rules):
- each service gets only the credentials it needs (design review #1), so a compromised worker can't mint tokens,
  use the LLM key, or read buckets it has no business in; the extractor that opens hostile files is isolated;
- the setup keeps its promises: the index init never touches a live alias, the quarantine expires;
- values two places share agree (embedding model, sandbox limits, upload limit, dev tokens, retry topics, the lag
  alert's groups);
- names something outside the code holds stay as they are, in the config and in the workers' wiring
  (DESIGN_LOG 27)."""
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
        assert user == ("postgres" if name == "migrate" else "giodat"), name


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
    # its limits only: no database, storage or token credentials
    assert set(ex.get("environment") or {}) == {"EXTRACT_TIMEOUT_S", "EXTRACT_MEM_BYTES"}
    assert ex["read_only"] is True and ex["cap_drop"] == ["ALL"]
    worker = COMPOSE["worker-extract"]
    assert worker["environment"]["EXTRACT_SOCKET"].startswith("/run/extract/")  # parsing never runs in the worker
    assert "extract-sock:/run/extract" in ex["volumes"] and "extract-sock:/run/extract" in worker["volumes"]


def test_init_es_never_touches_an_existing_alias():
    # compose re-runs one-shot services on every `up` / `run`: after `reindex --swap`, re-adding
    # chunks-v1 put two indexes behind `chunks`, and every write to it failed (2026-11-03)
    script = COMPOSE["init-es"]["command"][0]
    assert script.index("_alias/chunks") < script.index("-X PUT") and "exit 0" in script


def test_queries_and_chunks_are_embedded_with_the_same_model():
    # the API embeds queries, worker-index (and reindex) the chunks: one model, or vector search is noise
    keys = ("EMBEDDER", "EMBEDDING_URL", "EMBEDDING_MODEL", "EMBEDDING_DIMS",
            "EMBEDDING_QUERY_PREFIX", "EMBEDDING_DOCUMENT_PREFIX")
    seen = {tuple(APP[name].get(k) for k in keys) for name in ("api", "api-internal", "worker-index")}
    assert len(seen) == 1
    model = APP["api"]["EMBEDDING_MODEL"]
    assert model in COMPOSE["embeddings"]["command"]
    template = json.loads((ROOT / "es/chunks-index.json").read_text())["mappings"]
    assert template["_meta"]["embedding_model"] == model  # a fresh stack's index matches its embedder
    assert template["properties"]["embedding"]["dims"] == int(APP["api"]["EMBEDDING_DIMS"])


def test_quarantined_uploads_expire():
    # rejected uploads are kept outside the quota: without an expiry they'd be unlimited storage
    rule = json.loads((ROOT / "seaweedfs/quarantine-lifecycle.json").read_text())["Rules"][0]
    assert rule["Status"] == "Enabled" and 0 < rule["Expiration"]["Days"] <= 90
    script = COMPOSE["init-buckets"]["command"][0]
    assert "--bucket uploads-quarantine --lifecycle-configuration file:///quarantine-lifecycle.json" in script


def test_the_worker_and_the_extractor_agree_on_the_sandbox_limits():
    # the worker sends them, the extractor enforces them: a value set on one side only
    # (e.g. a longer EXTRACT_TIMEOUT_S for big PDFs) would silently be capped by the other
    for key in ("EXTRACT_TIMEOUT_S", "EXTRACT_MEM_BYTES"):
        assert COMPOSE["extractor"]["environment"][key] == APP["worker-extract"][key], key


def test_the_browser_upload_limit_is_the_apis():
    # invariant 14: the web app refuses big files before hashing them; with a higher limit than the
    # API's, a 50 MB PDF is hashed in the browser and only then rejected by the API as too_large
    web_limit = COMPOSE["web"]["build"]["args"]["NEXT_PUBLIC_MAX_UPLOAD_BYTES"]
    assert web_limit == APP["api"]["MAX_FILE_BYTES"], (web_limit, APP["api"]["MAX_FILE_BYTES"])


def test_the_web_apps_dev_login_signs_tokens_the_api_accepts():
    # the dev login mints HS256 tokens the API verifies: secret, issuer and audience must match
    for app in ("web", "admin-web"):
        env = COMPOSE[app]["environment"]
        for key in ("SECRET", "ISSUER", "AUDIENCE"):
            assert env[f"DEV_JWT_{key}"] == APP["api"][f"JWT_{key}"], (app, key)


def test_every_retry_tier_has_its_topic():
    # a tier without its topic can't be published to: retries would fail instead of waiting
    from giodat.config import parse_retry_tiers

    created = COMPOSE["init-topics"]["command"][0].split()
    for tier in parse_retry_tiers(APP["worker-scan"]["RETRY_TIERS"]):
        assert tier.topic in created, tier.topic


def test_the_consumer_lag_alert_watches_the_workers_consumer_groups():
    # the alert matches group ids by name: a prefix it doesn't match leaves a stuck stage unalerted
    from giodat.bootstrap import GROUP_PREFIX

    rules = (ROOT / "observability/alerts.yml").read_text()
    assert f'consumergroup=~"{GROUP_PREFIX}.*", consumergroup!="{GROUP_PREFIX}retrier"' in rules


def test_the_workers_consumer_groups_keep_their_names(settings, monkeypatch):
    # Kafka keeps each group's offsets by name: a renamed group starts over (DESIGN_LOG 27)
    from giodat.bootstrap import Container

    c = Container(settings, memory=True)
    groups, real = [], c.consumer

    def recording(group_id, topics, **kw):
        groups.append(group_id)
        return real(group_id, topics, **kw)

    monkeypatch.setattr(c, "consumer", recording)
    c.stage_runner("scan")
    c.retrier()
    assert groups == ["giodat-scan", "giodat-retrier"]


def test_the_oidc_client_ids_and_audience_keep_the_names_the_idp_has_registered():
    # a real IdP has these registered, and the mock accepts any, so only this notices a renamed one (DESIGN_LOG 27)
    oidc = yaml.safe_load((ROOT / "docker-compose.oidc.yml").read_text())["services"]
    env = {name: svc.get("environment") or {} for name, svc in oidc.items()}
    assert {n: e["OIDC_CLIENT_ID"] for n, e in env.items() if "OIDC_CLIENT_ID" in e} == {
        "web": "giodat-web", "admin-web": "giodat-admin", "operator-web": "giodat-operator"}
    assert {n: e["JWT_AUDIENCE"] for n, e in env.items() if "JWT_AUDIENCE" in e} == {
        "api": "giodat", "api-internal": "giodat"}


def test_the_web_app_waits_for_an_answer_longer_than_the_api_lets_the_llm_take():
    # otherwise a slow answer shows the user a web-side timeout instead of the answer or the API's 503
    import re

    from giodat.config import Settings

    lib = (ROOT / "apps/web/lib/askTimeout.ts").read_text()
    found = re.search(r"ASK_TIMEOUT_DEFAULT_MS = ([\d_]+);", lib)
    assert found, "the web app's ask timeout default moved: update this test"
    web_default_s = int(found.group(1).replace("_", "")) / 1000
    assert web_default_s > Settings().llm_timeout_s          # the base stack: both defaults
    overlay = yaml.safe_load((ROOT / "docker-compose.ollama.yml").read_text())
    llm_timeout_s = float(overlay["x-local-llm"]["LLM_TIMEOUT_S"])
    assert int(overlay["services"]["web"]["environment"]["ASK_TIMEOUT_MS"]) / 1000 > llm_timeout_s



def test_on_kind_terraform_owns_every_credential_and_the_overlay_deletes_the_bases():
    # deploy/terraform makes every Secret (from TF_VAR_*); the kind overlay must delete each of the base's, or two
    # owners write one Secret (a value flipping on every apply) and compose's dev keys come back
    base = {d["metadata"]["name"] for d in yaml.safe_load_all((ROOT / "deploy/k8s/base/secrets.yaml").read_text())
            if d and d["kind"] == "Secret"}
    generated = {g["name"] for g in yaml.safe_load((ROOT / "deploy/k8s/base/kustomization.yaml").read_text())
                 ["secretGenerator"]}
    overlay = yaml.safe_load((ROOT / "deploy/k8s/overlays/kind/kustomization.yaml").read_text())
    deleted = {d["metadata"]["name"] for p in overlay["patches"] if "$patch: delete" in p["patch"]
               for d in [yaml.safe_load(p["patch"])] if d["kind"] == "Secret"}
    assert deleted == base | generated
    # and Terraform makes each: by name, or the storage ones from s3.json's identities (s3-<name>)
    main_tf = (ROOT / "deploy/terraform/main.tf").read_text()
    storage = {"s3-" + i["name"] for i in json.loads((ROOT / "seaweedfs/s3.json").read_text())["identities"]}
    assert '"s3-${each.key}"' in main_tf and storage <= base
    assert all(f'"{n}"' in main_tf for n in (base | generated) - storage)


def test_on_kind_the_ingress_nodeport_is_the_one_kind_maps_to_the_host():
    import re
    kind = yaml.safe_load((ROOT / "deploy/terraform/kind.yaml").read_text())
    mapped = {m["containerPort"] for n in kind["nodes"] for m in n.get("extraPortMappings", [])}
    node_port = re.search(r"web\s*=\s*\{\s*nodePort\s*=\s*(\d+)", (ROOT / "deploy/terraform/main.tf").read_text())
    assert node_port and mapped == {int(node_port.group(1))}


def test_on_kind_every_elasticsearch_user_a_pod_gets_has_a_role():
    # the overlay gives pods es-user-<name>; deploy/terraform/elasticsearch.tf makes one per entry of es_roles
    import re
    overlay = (ROOT / "deploy/k8s/overlays/kind/kustomization.yaml").read_text()
    given = set(re.findall(r"name: es-user-([a-z]+)", overlay))
    es_tf = (ROOT / "deploy/terraform/elasticsearch.tf").read_text()
    roles_block = es_tf.split("es_roles = {", 1)[1].split("\n  }", 1)[0]
    roles = set(re.findall(r"^\s+([a-z]+)\s+=\s+\[", roles_block, re.M))
    assert given and given <= roles and {"search", "index", "acl", "deleter", "admin"} == roles
    # with TLS on: each of those pods also gets ECK's CA, and ES_URL is https
    patches = [yaml.safe_load(p["patch"]) for p in yaml.safe_load(overlay)["patches"] if "es-user-" in p["patch"]]
    for p in patches:
        env = {e["name"] for e in p["spec"]["template"]["spec"]["containers"][0]["env"]}
        assert "ES_CA_CERT" in env, p["metadata"]["name"]
    assert 'value: "https://elasticsearch:9200"' in overlay
