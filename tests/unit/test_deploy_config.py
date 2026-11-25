"""Checks on the deploy config (compose files, seaweedfs/s3.json, the ES mapping, lifecycle and alert rules):
- each service gets only the credentials it needs (design review #1), so a compromised worker can't mint tokens,
  use the LLM key, or read buckets it has no business in; the extractor that opens hostile files is isolated;
- the setup keeps its promises: the index init never touches a live alias, the quarantine expires;
- values two places share agree (embedding model, sandbox limits, upload limit, dev tokens, retry topics, the lag
  alert's groups);
- names something outside the code holds stay as they are, in the config and in the workers' wiring
  (ADR 27).
The kind lab's checks read what Argo CD applies: the overlay rendered by kustomize (ADR 66; Docker, else skipped)."""
import functools
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]
IDENTITIES = {i["credentials"][0]["accessKey"]: set(i["actions"])
              for i in json.loads((ROOT / "seaweedfs/s3.json").read_text())["identities"]}
APP = {name: svc["environment"] for name, svc in COMPOSE.items() if "DATABASE_URL" in (svc.get("environment") or {})}
API = {"api", "api-internal"}


# ------------------------------------------------------------------ the kind overlay, as Argo CD renders it
OVERLAY_FILE = ROOT / "deploy/k8s/overlays/kind/kustomization.yaml"
OVERLAY = yaml.safe_load(OVERLAY_FILE.read_text())
# Argo CD v3.6.1's own kustomize (deploy/terraform/argocd.tf): keep the two at one version, so the tests check what it
# applies. Through Docker, as tests/pgfixture.py's Postgres
KUSTOMIZE_IMAGE = (
    "registry.k8s.io/kustomize/kustomize:v5.8.3@sha256:429eda4a1c76a7de458d0c4ca3ded9b5d764899ff6bdaeccc1d98b1b6ee873e4"
)


@functools.cache
def _render_kind() -> tuple[tuple[dict, ...], str, bool]:
    """(objects, problem, broken): `broken` is kustomize refusing the overlay (always a failure); no Docker, a
    daemon that doesn't answer (its client exits 1 then, like kustomize: so asked first), or Docker unable to run the
    image (its exit codes 125 and up) is the environment's (a skip, unless required)."""
    cmd = ["docker", "run", "--rm", "-v", f"{ROOT}:/repo:ro", "-w", "/repo", KUSTOMIZE_IMAGE, "build",
           "--load-restrictor", "LoadRestrictionsNone", "deploy/k8s/overlays/kind"]
    try:
        subprocess.run(["docker", "version"], capture_output=True, text=True, timeout=30, check=True)
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        return (), f"no Docker: {(getattr(e, 'stderr', None) or str(e)).strip()}", False
    if proc.returncode:
        return (), proc.stderr.strip(), proc.returncode < 125
    return tuple(d for d in yaml.safe_load_all(proc.stdout) if d), "", False


def on_kind(*kinds: str) -> list[dict]:
    """What Argo CD applies on kind (`kustomize build` of the overlay), every object or those of the kinds named."""
    docs, problem, broken = _render_kind()
    if broken or (problem and os.environ.get("GIODAT_REQUIRE_KUSTOMIZE") == "1"):
        pytest.fail(f"can't render the kind overlay: {problem}")
    if problem:
        pytest.skip(f"can't render the kind overlay: {problem}")
    return [d for d in docs if not kinds or d["kind"] in kinds]


def kind_object(kind: str, name: str) -> dict:
    (d,) = [d for d in on_kind(kind) if d["metadata"]["name"] == name]
    return d


def test_a_docker_daemon_that_does_not_answer_is_reported_as_text(monkeypatch, tmp_path):
    if not shutil.which("docker"):
        pytest.skip("no docker client")
    monkeypatch.setenv("DOCKER_HOST", f"unix://{tmp_path}/no-daemon.sock")
    docs, problem, broken = _render_kind.__wrapped__()
    assert (docs, broken) == ((), False)
    assert problem.startswith("no Docker: ") and "b'" not in problem and "\\n" not in problem


WORKLOADS = ("Deployment", "StatefulSet", "Job", "CronJob")


def pod_of(d: dict) -> dict:
    """A workload's pod spec (a CronJob's through its job template)."""
    spec = d["spec"]["jobTemplate"]["spec"] if d["kind"] == "CronJob" else d["spec"]
    return spec["template"]["spec"]


def deleted_by_the_overlay() -> set[tuple[str, str]]:
    """The base's objects kind doesn't run: the overlay's patches that are a whole-object `$patch: delete`
    (checked against the render: test_the_overlays_deletes_are_exactly_what_kind_leaves_out)."""
    docs = [yaml.safe_load(p["patch"]) for p in OVERLAY["patches"]]
    return {(d["kind"], d["metadata"]["name"]) for d in docs if isinstance(d, dict) and d.get("$patch") == "delete"}


def base_docs(*files: str) -> list[dict]:
    """The base's resources (every file, or the ones named)."""
    paths = [ROOT / "deploy/k8s/base" / f for f in files] or sorted((ROOT / "deploy/k8s/base").glob("*.yaml"))
    return [d for f in paths for d in yaml.safe_load_all(f.read_text()) if d]


def test_only_the_api_holds_the_token_secret_and_the_llm_key():
    assert API <= set(APP)
    for name, env in APP.items():
        for secret in ("JWT_SECRET", "ANTHROPIC_API_KEY"):
            assert (secret in env) == (name in API), f"{name}: {secret}"


def test_services_use_the_restricted_database_role():
    for name, env in APP.items():
        user = env["DATABASE_URL"].split("//")[1].split(":")[0]
        # the superuser only for the roles (db-roles), the schema owner (no superuser) only for migrate
        assert user == {"init-db-roles": "postgres", "migrate": "giodat_owner"}.get(name, "giodat"), name


def test_storage_keys_are_scoped_per_service():
    keys = {name: env.get("S3_ACCESS_KEY", "") for name, env in APP.items()}
    assert "devkey" not in keys.values()  # the setup identity (Admin) is for init-buckets only
    for name, key in keys.items():
        assert key == "" or key in IDENTITIES, f"{name}: unknown key {key}"
        assert key == "" or "Admin" not in IDENTITIES[key], name
    # the worker that opens hostile files reads the clean bucket and writes extracted text. Its code no longer writes
    # the clean bucket (ADR 70 step 2), but the right goes only with step 3: a rollout or rollback still runs step-1
    # pods that do (expand/contract: a right is taken after the code stops needing it)
    assert IDENTITIES[keys["worker-extract"]] == {"Read:uploads-clean", "Write:uploads-clean",
                                                   "Write:uploads-artifacts"}
    # the one-off move of old artifacts (ADR 70 step 2), and nothing more: no other bucket, no Admin
    assert IDENTITIES[keys["artifacts-move"]] == {"List:uploads-clean", "Read:uploads-clean", "Write:uploads-clean",
                                                   "Read:uploads-artifacts", "Write:uploads-artifacts"}
    assert IDENTITIES[keys["worker-index"]] == {"Read:uploads-artifacts", "Read:uploads-clean"}   # read-only
    assert keys["worker-relay"] == keys["worker-retrier"] == keys["worker-acl"] == ""
    assert "dlq-replay" not in APP and "S3_ACCESS_KEY" not in COMPOSE["dlq-replay"]["environment"]   # Kafka only
    # the orphan sweep lists and deletes in the buckets it sweeps, and nothing else (the quarantine expires itself)
    assert IDENTITIES[keys["orphan-sweep"]] == {f"{a}:uploads-{b}" for a in ("List", "Write")
                                                 for b in ("untrusted", "clean", "artifacts")}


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
    create = script.index("-X PUT http://elasticsearch:9200/chunks-v1")
    assert script.index("_alias/chunks") < create and "exit 0" in script[script.index("_alias/chunks"):create]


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

    # compose's kafka-setup and kind's KafkaTopics both create access.json's topics
    created = json.loads((ROOT / "kafka/access.json").read_text())["topics"]
    for tier in parse_retry_tiers(APP["worker-scan"]["RETRY_TIERS"]):
        assert tier.topic in created, tier.topic


def test_the_consumer_lag_alert_watches_the_workers_consumer_groups():
    # the alert matches group ids by name: a prefix it doesn't match leaves a stuck stage unalerted
    from giodat.bootstrap import GROUP_PREFIX

    rules = (ROOT / "observability/alerts.yml").read_text()
    # not the retrier (it holds messages on purpose) nor the DLQ replay (run by hand: its lag is the DLQ's depth)
    assert (f'consumergroup=~"{GROUP_PREFIX}.*", consumergroup!~"{GROUP_PREFIX}(retrier|replay)"') in rules


def test_the_workers_consumer_groups_keep_their_names(container, settings, monkeypatch):
    # Kafka keeps each group's offsets by name: a renamed group starts over (ADR 27)

    c = container(settings)
    groups, real = [], c.consumer

    def recording(group_id, topics, **kw):
        groups.append(group_id)
        return real(group_id, topics, **kw)

    monkeypatch.setattr(c, "consumer", recording)
    c.stage_runner("scan")
    c.retrier()
    assert groups == ["giodat-scan", "giodat-retrier"]


def test_the_oidc_client_ids_and_audience_keep_the_names_the_idp_has_registered():
    # a real IdP has these registered, and the mock accepts any, so only this notices a renamed one (ADR 27)
    oidc = yaml.safe_load((ROOT / "docker-compose.oidc.yml").read_text())["services"]
    env = {name: svc.get("environment") or {} for name, svc in oidc.items()}
    assert {n: e["OIDC_CLIENT_ID"] for n, e in env.items() if "OIDC_CLIENT_ID" in e} == {
        "web": "giodat-web", "admin-web": "giodat-admin", "operator-web": "giodat-operator"}
    assert {n: e["JWT_AUDIENCE"] for n, e in env.items() if "JWT_AUDIENCE" in e} == {
        "api": "giodat", "api-internal": "giodat"}


def test_the_web_app_waits_for_an_answer_longer_than_the_api_lets_the_llm_take():
    # otherwise a slow answer shows the user a web-side timeout instead of the answer or the API's 503

    from giodat.config import Settings

    lib = (ROOT / "apps/web/lib/askTimeout.ts").read_text()
    found = re.search(r"ASK_TIMEOUT_DEFAULT_MS = ([\d_]+);", lib)
    assert found, "the web app's ask timeout default moved: update this test"
    web_default_s = int(found.group(1).replace("_", "")) / 1000
    assert web_default_s > Settings().llm_timeout_s          # the base stack: both defaults
    overlay = yaml.safe_load((ROOT / "docker-compose.ollama.yml").read_text())
    llm_timeout_s = float(overlay["x-local-llm"]["LLM_TIMEOUT_S"])
    assert int(overlay["services"]["web"]["environment"]["ASK_TIMEOUT_MS"]) / 1000 > llm_timeout_s



def test_on_kind_eso_makes_every_credential_and_the_overlay_deletes_the_bases():
    # the values live in OpenBao; ESO makes each Secret (charts/secrets); the kind overlay deletes the base's dev ones,
    # or two owners write one Secret (a value flipping back and forth) and compose's dev keys come back
    base = {d["metadata"]["name"] for d in yaml.safe_load_all((ROOT / "deploy/k8s/base/secrets.yaml").read_text())
            if d and d["kind"] == "Secret"}
    generated = {g["name"] for g in yaml.safe_load((ROOT / "deploy/k8s/base/kustomization.yaml").read_text())
                 ["secretGenerator"]}
    assert not on_kind("Secret")                                 # none of the base's (or generated) reaches kind
    chart = (ROOT / "deploy/terraform/charts/secrets/templates/secrets.yaml").read_text()
    made = set(re.findall(r'"name" "([\w-]+)" "root"', chart)) | {"web-auth", "admin-web-auth", "operator-web-auth"}
    storage = {"s3-" + i["name"] for i in json.loads((ROOT / "seaweedfs/s3.json").read_text())["identities"]}
    assert "s3-%s" in chart and storage <= base                 # the s3-<identity> Secrets, one per identity
    assert (base | generated) - storage <= made
    # and Terraform holds no credential: its only Secrets are the Elasticsearch roles file and the backups store's CA
    # certificate (public; the chart's endpointCA reads a Secret)
    tf = " ".join(p.read_text() for p in sorted((ROOT / "deploy/terraform").glob("*.tf")))
    assert sorted(re.findall(r'resource "kubernetes_secret_v1" "(\w+)"', tf)) == ["es_roles", "pgbackups_ca"]
    assert not re.search(r'variable "[\w]*(password|secret|_key)[\w]*"', tf)


def test_on_kind_the_ingress_nodeport_is_the_one_kind_maps_to_the_host():
    kind = yaml.safe_load((ROOT / "deploy/terraform/kind.yaml").read_text())
    mapped = {m["containerPort"] for n in kind["nodes"] for m in n.get("extraPortMappings", [])}
    main = (ROOT / "deploy/terraform/main.tf").read_text()
    # the one mapped port is Traefik's TLS entrypoint (STATUS: kind closer to production, d): HTTPS only at the edge
    node_port = re.search(r"websecure\s*=\s*\{[^}]*nodePort\s*=\s*(\d+)", main)
    assert node_port and mapped == {int(node_port.group(1))}
    assert re.search(r"web\s*=\s*\{\s*expose\s*=\s*\{\s*default\s*=\s*false", main)   # no plain HTTP


def test_on_kind_the_edge_serves_https_with_a_certificate_cert_manager_issues_for_every_host():
    ingress = kind_object("Ingress", "public")
    hosts = {r["host"] for r in ingress["spec"]["rules"]}
    (tls,) = ingress["spec"]["tls"]
    assert set(tls["hosts"]) == hosts and tls["secretName"]
    assert ingress["metadata"]["annotations"]["cert-manager.io/cluster-issuer"] == "giodat-edge"
    edge = (ROOT / "deploy/terraform/edge.tf").read_text()
    assert 'name = "giodat-edge"' in edge and "isCA" in edge


ES_ROLES = json.loads((ROOT / "es/roles.json").read_text())        # who may do what: the one definition
ES_USERS = {r.removeprefix("giodat_") for r in ES_ROLES}            # search, index, acl, deleter, admin
ES_CLIENTS = {"api", "api-internal", "worker-index", "worker-acl", "worker-deleter"}   # the code that calls it


def test_on_kind_every_elasticsearch_client_gets_a_user_with_a_role_and_ecks_ca():
    assert 'file("${path.module}/../../es/roles.json")' in (ROOT / "deploy/terraform/elasticsearch.tf").read_text()
    given = {}
    for doc in on_kind(*WORKLOADS):
        spec = pod_of(doc)
        container = spec["containers"][0]
        env = {e["name"]: e for e in container.get("env", [])}
        if "ES_USERNAME" not in env:
            continue
        secret = env["ES_USERNAME"]["valueFrom"]["secretKeyRef"]["name"]
        given[doc["metadata"]["name"]] = secret.removeprefix("es-user-")
        # with TLS on: the CA file it points at is mounted from ECK's public CA Secret
        mount = {m["name"]: m["mountPath"] for m in container["volumeMounts"]}["es-ca"]
        assert env["ES_CA_CERT"]["value"].startswith(mount + "/"), doc["metadata"]["name"]
        assert {v["name"]: v for v in spec["volumes"]}["es-ca"]["secret"]["secretName"] == "giodat-es-http-certs-public"
    assert set(given) == ES_CLIENTS | {"init-es"} and set(given.values()) <= ES_USERS
    assert kind_object("ConfigMap", "app-config")["data"]["ES_URL"].startswith("https://")


def test_in_compose_every_elasticsearch_client_has_a_user_init_es_creates():
    users = {name: svc["environment"].get("ES_USERNAME") for name, svc in COMPOSE.items()
             if isinstance(svc.get("environment"), dict) and "ES_USERNAME" in svc["environment"]}
    assert set(users) == ES_CLIENTS and {u.removeprefix("giodat-") for u in users.values()} <= ES_USERS
    init_env = COMPOSE["init-es"]["environment"]
    assert {k.removeprefix("ES_PW_").lower() for k in init_env if k.startswith("ES_PW_")} == ES_USERS
    for name, user in users.items():   # the password it uses is the one init-es sets
        assert COMPOSE[name]["environment"]["ES_PASSWORD"] == init_env["ES_PW_" + user.removeprefix("giodat-").upper()]
    assert COMPOSE["elasticsearch"]["environment"]["xpack.security.enabled"] == "true"


def test_on_kind_the_repointed_services_select_the_clusters_terraform_names():
    # a chart names its cluster its own way unless told (eck-elasticsearch made it "<release>-eck-elasticsearch" and
    # the Service selected nothing): the overlay's Services and Terraform's fullnameOverride must agree
    services = {d["metadata"]["name"]: d["spec"] for d in on_kind("Service")}
    tf = {f: (ROOT / "deploy/terraform" / f).read_text() for f in ("elasticsearch.tf", "postgres.tf")}
    found = {f: re.search(r'fullnameOverride\s*=\s*"([^"]+)"', t) for f, t in tf.items()}
    name = {f: m.group(1) for f, m in found.items() if m}
    assert set(name) == set(tf)
    es_cluster = {"elasticsearch.k8s.elastic.co/cluster-name": name["elasticsearch.tf"]}
    assert services["elasticsearch"]["selector"] == es_cluster
    assert services["postgres"]["externalName"].startswith(name["postgres.tf"] + "-rw.")   # CNPG's primary Service
    # `kafka`: Terraform's, not the app's: SeaweedFS (Terraform) needs the name before Argo CD deploys the app (on a
    # fresh cluster its filer crash-looped on "lookup kafka: no such host" and the install timed out, 2026-11-18)
    kafka = yaml.safe_load((ROOT / "deploy/terraform/charts/kafka/values.yaml").read_text())["name"]
    kafka_tf = (ROOT / "deploy/terraform/kafka.tf").read_text()
    assert re.search(r'external_name\s*=\s*"' + kafka + r'-kafka-bootstrap\.', kafka_tf)   # Strimzi's bootstrap
    assert "kafka" not in services
    assert "kubernetes_service_v1.kafka" in (ROOT / "deploy/terraform/seaweedfs.tf").read_text()


def test_ci_jobs_run_only_on_labels_the_isolated_runner_offers():
    # pull requests' jobs run on the disposable runner VM (deploy/ci-runner), never on a developer's machine: every
    # workflow's runs-on must be one of its labels, and each tool it downloads is checked against a pinned checksum
    cloud = (ROOT / "deploy/ci-runner/cloud-init.yaml").read_text()
    config = yaml.safe_load(next(f["content"] for f in yaml.safe_load(cloud)["write_files"]
                                 if f["path"] == "/etc/ci-runner/config.yaml"))
    offered = {label.split(":", 1)[0] for label in config["runner"]["labels"]}
    assert all("@sha256:" in label for label in config["runner"]["labels"] if "docker://" in label)   # by digest
    for wf in (ROOT / ".github/workflows").glob("*.yml"):
        for name, job in yaml.safe_load(wf.read_text())["jobs"].items():
            assert job["runs-on"] in offered, f"{wf.name}:{name} runs on {job['runs-on']!r}"
    downloads = re.findall(r"curl -fsSLo (\S+) https://", cloud)
    assert downloads and all(re.search(rf'echo "[0-9a-f]{{64}}  {re.escape(d)}" \| sha256sum -c -', cloud)
                             for d in downloads)


def test_on_kind_the_postgres_backup_identity_reaches_its_bucket_only():
    # it lives at the store outside the cluster (deploy/pgbackups/setup.sh), no longer among the cluster's identities
    tf = (ROOT / "deploy/terraform/postgres.tf").read_text()
    setup = (ROOT / "deploy/pgbackups/setup.sh").read_text()
    actions = re.search(r'"name": "cnpg".*?"actions": \[([^\]]*)\]', setup)
    assert actions and set(re.findall(r'"([^"]+)"', actions.group(1))) == {
        "Read:pg-backups", "Write:pg-backups", "List:pg-backups"}
    assert "pgbackup" not in (ROOT / "deploy/terraform/secrets.tf").read_text().replace("pgbackups", "")
    assert re.search(r'destinationPath\s*=\s*"s3://pg-backups/', tf)
    # through the Barman Cloud plugin (CNPG 1.31 removes the built-in method): the archiver, backups, the schedule
    assert '"barmanObjectStore"' not in tf and tf.count('"barman-cloud.cloudnative-pg.io"') == 3


KAFKA = json.loads((ROOT / "kafka/access.json").read_text())   # who may do what in Kafka: the one definition


def test_kafka_topics_are_the_ones_the_init_job_creates_and_the_app_uses():

    from giodat.config import Settings
    script = (ROOT / "deploy/k8s/base/init-jobs.yaml").read_text()
    loop = re.search(r"for t in (.*?); do", script, re.S)
    assert loop
    created = set(loop.group(1).replace("\\", " ").split())
    assert set(KAFKA["topics"]) == created
    s = Settings()
    assert set(s.stage_topics) | {s.topics.dlq} <= set(KAFKA["topics"])


def test_on_kind_every_kafka_client_logs_in_as_a_user_with_only_its_own_reads():
    logins = {}
    for doc in on_kind(*WORKLOADS):   # a CronJob too: the runbook's tools
        env = {e["name"]: e for e in pod_of(doc)["containers"][0].get("env", [])}
        if "KAFKA_USERNAME" not in env:
            continue
        assert env["KAFKA_SECURITY_PROTOCOL"]["value"] == "SASL_SSL"
        assert env["KAFKA_BOOTSTRAP"]["value"] == "kafka:9093"
        assert env["KAFKA_PASSWORD"]["valueFrom"]["secretKeyRef"]["name"] == env["KAFKA_USERNAME"]["value"]
        logins[doc["metadata"]["name"]] = env["KAFKA_USERNAME"]["value"]
    # every user is someone's, every login has a user (the exporter is compose's: kind has no Prometheus)
    assert set(logins.values()) == set(KAFKA["users"]) - {"giodat-exporter"}
    # a stage worker reads its own topic only (and the retrier the retry tiers): nobody reads what isn't theirs
    reads = {u: {a["name"] for a in acls if a["type"] == "topic" and "Read" in a["operations"]}
             for u, acls in KAFKA["users"].items()}
    assert reads["giodat-scan"] == {"files.uploaded"} and reads["giodat-relay"] == set()
    assert reads["giodat-api"] == reads["giodat-api-internal"] == reads["giodat-reconciler"] == set()
    assert KAFKA["anonymous"] == [{"type": "topic", "name": "seaweedfs_filer", "patternType": "literal",
                                   "operations": ["Write", "Describe"]}]   # SeaweedFS: its topic, write only


def test_the_dlq_replay_reads_only_the_dlq_and_writes_only_the_stage_topics(settings):
    # one owner per shared value: the topics the replay may send to are the ones the code allows (stage_topics)
    acls = KAFKA["users"]["giodat-replay"]

    def topics(op: str) -> set[str]:
        return {a["name"] for a in acls if a["type"] == "topic" and op in a["operations"]}
    assert topics("Read") == {settings.topics.dlq}
    assert topics("Write") == set(settings.stage_topics)


def test_in_compose_every_kafka_client_logs_in_with_the_password_kafka_setup_sets():
    import importlib.util
    spec = importlib.util.spec_from_file_location("kafka_setup", ROOT / "deploy/kafka_setup.py")
    assert spec and spec.loader
    kafka_setup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(kafka_setup)
    password_env = kafka_setup.password_env
    setup = COMPOSE["kafka-setup"]["environment"]
    logins = {name: svc["environment"] for name, svc in COMPOSE.items()
              if isinstance(svc.get("environment"), dict) and "KAFKA_USERNAME" in svc["environment"]}
    for name, env in logins.items():
        assert env["KAFKA_SECURITY_PROTOCOL"] == "SASL_PLAINTEXT" and env["KAFKA_BOOTSTRAP"] == "kafka:9094", name
        assert env["KAFKA_PASSWORD"] == setup[password_env(env["KAFKA_USERNAME"])], name
    exporter = " ".join(COMPOSE["kafka-exporter"]["command"])
    assert "--sasl.username=giodat-exporter" in exporter and setup[password_env("giodat-exporter")] in exporter
    used = {env["KAFKA_USERNAME"] for env in logins.values()} | {"giodat-exporter"}
    assert used == set(KAFKA["users"])                          # the same users as kind's, plus none
    assert {password_env(u) for u in KAFKA["users"]} <= set(setup)
    # the services that never touch Kafka keep no login (and plaintext: their settings would refuse SASL without one)
    assert "KAFKA_USERNAME" not in COMPOSE["worker-housekeeping"]["environment"]
    assert COMPOSE["kafka"]["environment"]["KAFKA_SUPER_USERS"] == "User:admin"


def test_in_compose_every_kafka_client_starts_after_its_user_exists():
    # a client that starts first fails to log in (the exporter exited for good)
    for name, svc in COMPOSE.items():
        logs_in = "KAFKA_USERNAME" in (svc.get("environment") or {}) or "--sasl.enabled" in (svc.get("command") or [])
        if logs_in:
            assert (svc.get("depends_on") or {}).get("kafka-setup", {}).get("condition") == \
                "service_completed_successfully", name


def test_on_kind_the_postgres_superuser_secret_tells_cnpg_to_reread_it():
    # CNPG applies a changed superuser password only from a Secret labelled cnpg.io/reload (else a rotation in OpenBao
    # stops at the Secret: found 2026-11-11)
    chart = (ROOT / "deploy/terraform/charts/secrets/templates/secrets.yaml").read_text()
    block = chart.split("name: postgres-superuser", 1)[1].split("---", 1)[0]
    assert 'cnpg.io/reload: "true"' in block


def test_terraform_keeps_its_state_in_the_locked_bucket_the_tfstate_container_publishes_on_localhost():
    tf = (ROOT / "deploy/terraform/versions.tf").read_text()
    assert 'backend "s3"' in tf and re.search(r"use_lockfile\s*=\s*true", tf)
    endpoint = re.search(r's3\s*=\s*"https://127\.0\.0\.1:(\d+)"', tf)
    compose = yaml.safe_load((ROOT / "deploy/tfstate/docker-compose.yml").read_text())
    assert endpoint and compose["services"]["seaweedfs"]["ports"] == [f"127.0.0.1:{endpoint.group(1)}:8433"]


def test_on_kind_every_redis_client_gets_the_url_with_the_password():
    # app-config's REDIS_URL has no password (compose's); on kind Valkey requires one. Every container that reads
    # app-config or REDIS_URL must get it from the redis-url Secret: as an env entry (env beats envFrom), or an envFrom
    # source after app-config (a later source wins)
    checked = 0
    for d in on_kind(*WORKLOADS):
        pod = pod_of(d)
        for c in pod.get("containers", []) + pod.get("initContainers", []):
            sources = [e.get("configMapRef", e.get("secretRef", {})).get("name") for e in c.get("envFrom", [])]
            env = {e["name"]: e for e in c.get("env", [])}
            if "app-config" not in sources and "REDIS_URL" not in env:
                continue
            checked += 1
            if "REDIS_URL" in env:
                ref = env["REDIS_URL"].get("valueFrom", {}).get("secretKeyRef", {})
                ok = (ref.get("name"), ref.get("key")) == ("redis-url", "REDIS_URL")
            else:
                ok = "redis-url" in sources[sources.index("app-config"):]
            assert ok, f"{d['kind']} {d['metadata']['name']}/{c['name']} reads Redis's URL: give it redis-url"
    assert checked > 10


def test_on_kind_seaweedfs_runs_without_cluster_rights_and_with_the_repos_identities_and_notifications():
    tf = (ROOT / "deploy/terraform/seaweedfs.tf").read_text()

    def has(setting: str) -> bool:                       # whatever alignment terraform fmt gives the line
        return bool(re.search(setting.replace(" = ", r"\s*=\s*"), tf))

    # the chart's default ClusterRole may create and delete pods in every namespace: never for the upload store
    assert has("createClusterRole = false") and has("automountServiceAccountToken = false")
    assert has(r"resizeHook = \{ enabled = false \}")
    assert 'file("${path.module}/../../seaweedfs/notification.toml")' in tf     # compose's file: one owner
    chart = (ROOT / "deploy/terraform/charts/secrets/templates/secrets.yaml").read_text()
    assert has('existingConfigSecret = "seaweedfs-identities"') and "seaweedfs_s3_config: |" in chart
    # the chart sets no security context: every component gets ours (non-root, seccomp, no escalation)
    assert tf.count("merge(local.seaweedfs_security, {") == 4
    assert has("runAsNonRoot = true") and has('type = "RuntimeDefault"') and has("allowPrivilegeEscalation = false")
    # the gateway reads its keys only at start: Reloader must restart it when they're rotated
    assert has(r'annotations = \{ "reloader.stakater.com/auto" = "true" \}')


def test_postgres_goes_through_pgbouncer_and_the_login_role_holds_the_settings_statement_timeout():
    # PgBouncer refuses the `options` that carry a per-connection timeout: the services send none (0) and the login
    # role holds the default instead, set where each environment makes the login; one PgBouncer, prepared statements on

    from giodat.config import Settings
    # db-roles sets it on the login from DB_STATEMENT_TIMEOUT_MS (test_migrate: a new login gets 5 s): compose's
    # and kind's db-roles leave that setting at its default, so the login holds the one the services' Settings name
    assert Settings().db_statement_timeout_ms == 5000
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    roles = compose["services"]["init-db-roles"]
    assert roles["command"][-1] == "db-roles" and "DB_STATEMENT_TIMEOUT_MS" not in roles["environment"]
    for name, svc in compose["services"].items():
        url = (svc.get("environment") or {}).get("DATABASE_URL", "") if isinstance(svc.get("environment"), dict) else ""
        if url:
            via_pooler = "@pgbouncer:6432/" in url
            # migrate: direct (its advisory lock); db-roles too (a superuser's session, once)
            assert via_pooler == (name not in ("migrate", "init-db-roles")), name
            if via_pooler:
                assert svc["environment"]["DB_STATEMENT_TIMEOUT_MS"] == "0", name
    image = compose["services"]["pgbouncer"]["image"]
    pg_tf = (ROOT / "deploy/terraform/postgres.tf").read_text()
    assert f'image = "{image}"' in pg_tf and re.search(r'poolMode\s*=\s*"transaction"', pg_tf)
    assert "max_prepared_statements = 200" in (ROOT / "pgbouncer/pgbouncer.ini").read_text()
    assert re.search(r'max_prepared_statements\s*=\s*"200"', pg_tf)
    chart = (ROOT / "deploy/terraform/charts/secrets/templates/secrets.yaml").read_text()
    assert "@giodat-pg-pooler-rw:5432/search" in chart and "@giodat-pg-r:5432/search" in chart


def test_jaeger_runs_one_capped_config_and_the_cluster_may_only_send_to_it():
    config = yaml.safe_load((ROOT / "observability/jaeger.yaml").read_text())
    assert config["extensions"]["jaeger_storage"]["backends"]["memstore"]["memory"]["max_traces"] > 0
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]["jaeger"]
    assert "./observability/jaeger.yaml:/etc/jaeger/config.yaml:ro" in compose["volumes"]
    assert all(p.startswith("127.0.0.1:") for p in compose["ports"])             # the UI on this machine only
    base = (ROOT / "deploy/k8s/base/kustomization.yaml").read_text()
    assert "config.yaml=../../../observability/jaeger.yaml" in base
    docs = [d for d in yaml.safe_load_all((ROOT / "deploy/k8s/base/infra.yaml").read_text()) if d]
    (policy,) = [d for d in docs if d["kind"] == "NetworkPolicy" and d["metadata"]["name"] == "jaeger-ingest-only"]
    assert [p["port"] for rule in policy["spec"]["ingress"] for p in rule["ports"]] == [4318]


def test_compose_publishes_every_port_on_this_machine_only_and_never_the_unauthenticated_storage_ones():
    # the dev stack's credentials are public (dev, dev-app, the dev keys): reachable from the network, anyone near the
    # machine could read the uploads or the database. SeaweedFS's filer (8888) and master (9333) have no auth at all
    for f in sorted(ROOT.glob("docker-compose*.yml")):
        services = (yaml.safe_load(f.read_text()) or {}).get("services") or {}
        for name, svc in services.items():
            for port in (svc or {}).get("ports") or []:
                assert str(port).startswith("127.0.0.1:"), f"{f.name}: {name} publishes {port} on every interface"
                assert str(port).split(":")[1] not in ("8888", "9333"), f"{f.name}: {name} publishes {port}"


def test_every_base_workload_runs_hardened():
    # non-root, seccomp RuntimeDefault, no privilege escalation, all capabilities dropped (audit 2026-11-11, finding 3).
    # ClamAV's init is root by design (clamd itself runs as clamav, uid 100): it keeps the five capabilities it needs
    exceptions = {"clamav": {"CHOWN", "DAC_OVERRIDE", "FOWNER", "SETUID", "SETGID"}}
    # the base's own Kafka, Postgres, Elasticsearch, Redis and SeaweedFS don't run on the kind lab (operators and
    # charts do, hardened there: seaweedfs.tf, the operators' defaults): the overlay deletes them
    seen = 0
    deleted = deleted_by_the_overlay()   # read without the render: this test is about the base
    for d in base_docs():
        if d.get("kind") not in WORKLOADS or (d["kind"], d["metadata"]["name"]) in deleted:
            continue
        spec = d["spec"].get("jobTemplate", {}).get("spec", d["spec"])["template"]["spec"]
        pod = spec.get("securityContext") or {}
        for c in spec["containers"]:
            ctx, name = c.get("securityContext") or {}, d["metadata"]["name"]
            seen += 1
            seccomp = (ctx.get("seccompProfile") or pod.get("seccompProfile") or {}).get("type")
            assert seccomp == "RuntimeDefault", name
            assert ctx.get("allowPrivilegeEscalation") is False and ctx["capabilities"]["drop"] == ["ALL"], name
            if name in exceptions:
                assert set(ctx["capabilities"].get("add", [])) <= exceptions[name], name
            else:
                assert ctx.get("runAsNonRoot", pod.get("runAsNonRoot")) is True, name
                assert not ctx["capabilities"].get("add"), name
    assert seen >= 20


def test_every_image_and_ci_action_is_pinned():
    # a floating tag (latest, stable, a bare major or minor) changes what runs without a commit: pin an exact version,
    # and a digest where the tag used to float; actions by commit SHA (audit 2026-11-11, finding 4)
    exact = re.compile(r":v?(cpu-)?\d+\.\d+\.\d+(-[a-z0-9.]+)?(@sha256:[0-9a-f]{64})?$|@sha256:[0-9a-f]{64}$")
    files = [*ROOT.glob("docker-compose*.yml"), *(ROOT / "deploy/k8s").rglob("*.yaml"),
             *(ROOT / "deploy/tfstate").glob("*.yml"), *(ROOT / "deploy/openbao").glob("*.yml"),
             *(ROOT / "deploy/pgbackups").glob("*.yml"), *(ROOT / "deploy/llm").glob("*.yml"),
             *(ROOT / "deploy/oidc").glob("*.yml"), *(ROOT / "deploy/registry").glob("*.yml"),
             *(ROOT / "tests/e2e").rglob("docker-compose*.yml"),
             *(ROOT / "deploy/terraform/charts").rglob("values.yaml"),
             ROOT / "Dockerfile", ROOT / "adapter/Dockerfile", *ROOT.glob("apps/*/Dockerfile")]
    refs = []
    for f in files:
        for m in re.finditer(r"(?m)^\s*(?:-\s*)?(?:image:\s*|FROM\s+)\"?([^\s\"]+)", f.read_text()):
            ref = m.group(1)
            if ref.startswith(("giodat", "deps", "build", "$")):   # our own images, build stages
                continue
            refs.append((f.name, ref))
            assert exact.search(ref), f"{f.name}: {ref} is not pinned"
    assert len(refs) >= 20
    # images in Terraform strings: a digest too (Renovate's regex manager for them needs it: renovate.json)
    for f in (ROOT / "deploy/terraform").glob("*.tf"):
        for ref in re.findall(r'image(?:Name)?\s*=\s*"([^"]+)"', f.read_text()):
            assert re.search(r":\d+\.\d+(\.\d+)?@sha256:[0-9a-f]{64}$", ref), f"{f.name}: {ref} is not pinned by digest"
    for name in ("openbao/openbao", "ghcr.io/cloudnative-pg/pgbouncer"):   # audit 2026-11-19, finding 3
        assert all("@sha256:" in r for _, r in refs if r.startswith(name)), name
    # CI's service images, and the Makefile's tool images (make lock, make alerts-test): by version and digest
    for f in (ROOT / ".github/workflows").glob("*.yml"):
        for ref in re.findall(r"(?m)^\s*image:\s*([^\s#]+)", f.read_text()):
            assert re.search(r":[\w.-]*\d+\.\d+[\w.-]*@sha256:[0-9a-f]{64}$", ref), f"{f.name}: {ref} is not pinned"
    makefile = (ROOT / "Makefile").read_text()
    tools = re.findall(r"(?m)^\w+_IMAGE\s*:=\s*(\S+)", makefile) + re.findall(r"--entrypoint promtool (\S+)", makefile)
    assert len(tools) == 3 and all("@sha256:" in t for t in tools), tools
    for f in (ROOT / ".github/workflows").glob("*.yml"):
        for uses in re.findall(r"uses:\s*([^\s#]+)", f.read_text()):
            assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", uses), f"{f.name}: {uses} not pinned by SHA"


def test_both_web_apps_send_a_content_security_policy():
    # the admin consoles are the privileged UI: an injected script must have nowhere to load from or post to
    for app in ("web", "admin-web"):
        config = (ROOT / "apps" / app / "next.config.mjs").read_text()
        assert '"Content-Security-Policy"' in config, app
        for directive in ("default-src 'self'", "frame-ancestors 'none'", "object-src 'none'", "base-uri 'self'"):
            assert directive in config, (app, directive)


def test_on_kind_postgres_backs_up_outside_the_cluster_over_verified_tls():
    # a backup inside the cluster dies with it (ADR 51): the store is deploy/pgbackups, reached over HTTPS with
    # its own CA, its key from OpenBao; the store is published on this machine only
    tf = (ROOT / "deploy/terraform/postgres.tf").read_text()
    assert re.search(r'endpointURL\s*=\s*"https://pgbackups:8433"', tf) and "seaweedfs:8333" not in tf
    assert re.search(r'endpointCA\s*=\s*\{ create = false, name = kubernetes_secret_v1.pgbackups_ca', tf)
    chart = (ROOT / "deploy/terraform/charts/secrets/templates/secrets.yaml").read_text()
    assert "remoteRef: {key: pgbackups, property: cnpg}" in chart
    store = yaml.safe_load((ROOT / "deploy/pgbackups/docker-compose.yml").read_text())["services"]["pgbackups"]
    assert all(str(p).startswith("127.0.0.1:") for p in store["ports"]) and store["networks"] == ["kind"]


def test_kind_monitoring_scrapes_what_compose_does_with_the_same_rules_and_job_names():

    # one set of alert rules for both (ADR 54): kind loads compose's file as it is
    tf = (ROOT / "deploy/terraform/monitoring.tf").read_text()
    assert 'yamldecode(file("${path.module}/../../observability/alerts.yml"))' in tf
    docs = list(yaml.safe_load_all((ROOT / "deploy/k8s/overlays/kind/monitoring.yaml").read_text()))
    monitors = {d["metadata"]["name"]: d for d in docs if d["kind"] == "PodMonitor"}

    def job(d: dict) -> str:
        return next(r["replacement"] for r in d["spec"]["podMetricsEndpoints"][0]["relabelings"]
                    if r["targetLabel"] == "job")
    # every API and worker Deployment carries the scrape label its PodMonitor selects, and declares METRICS_PORT
    # (app-config: the one owner) as `metrics`, the port the monitors and the policy name
    port = int(yaml.safe_load((ROOT / "deploy/k8s/base/config.yaml").read_text())["data"]["METRICS_PORT"])
    deployments = [d for f in ("api.yaml", "workers.yaml")
                   for d in yaml.safe_load_all((ROOT / "deploy/k8s/base" / f).read_text())
                   if d and d["kind"] == "Deployment" and d["metadata"]["name"] != "s3-event-adapter"]
    assert len(deployments) == 12
    for d in deployments:
        kind = "api" if d["metadata"]["name"] in ("api", "api-internal") else "worker"
        pod = d["spec"]["template"]
        assert pod["metadata"]["labels"]["giodat.io/metrics"] == kind, d["metadata"]["name"]
        ports = pod["spec"]["containers"][0]["ports"]
        assert {"name": "metrics", "containerPort": port} in ports, d["metadata"]["name"]
    assert monitors["giodat-api"]["spec"]["selector"]["matchLabels"] == {"giodat.io/metrics": "api"}
    assert monitors["giodat-workers"]["spec"]["selector"]["matchLabels"] == {"giodat.io/metrics": "worker"}
    assert {m["spec"]["podMetricsEndpoints"][0]["port"] for m in (monitors["giodat-api"], monitors["giodat-workers"])} \
        == {"metrics"}
    # compose's jobs (observability/prometheus.yml), which the rules select on (job="workers", job="kafka")
    compose_jobs = {j["job_name"] for j in yaml.safe_load((ROOT / "observability/prometheus.yml").read_text())
                    ["scrape_configs"]}
    # kind scrapes what compose does, plus what only kind has (CNPG's Postgres: the backup alerts)
    assert {job(m) for m in monitors.values()} == compose_jobs | {"postgres"}
    assert compose_jobs == {"api", "workers", "kafka"}
    rules = (ROOT / "observability/alerts.yml").read_text()
    assert set(re.findall(r'job="(\w+)"', rules)) <= compose_jobs
    # the overlay's own resources get no namespace from the base: each names it (else: `default`)
    assert all(d["metadata"].get("namespace") in ("giodat", "monitoring") for d in docs)
    policies = {d["metadata"]["name"]: d["spec"] for d in docs if d["kind"] == "NetworkPolicy"}
    # the metrics port answers Prometheus's pods only (not all of `monitoring`), on every scraped pod
    app = policies["metrics-from-prometheus-only"]
    assert app["podSelector"] == {"matchExpressions": [{"key": "giodat.io/metrics", "operator": "Exists"}]}
    (peer,) = app["ingress"][0]["from"]
    assert peer["podSelector"] == {"matchLabels": {"app.kubernetes.io/name": "prometheus"}}
    assert "namespaceSelector" in peer
    # and nothing outside `monitoring` reaches it (Alertmanager's API could silence the security alerts)
    mon = policies["monitoring-from-itself-only"]
    assert mon["podSelector"] == {} and [list(r) for r in mon["ingress"]] == [["from"]]
    assert all("namespaceSelector" not in p for r in mon["ingress"] for p in r["from"])
    # Grafana reads Secrets in its own namespace only (its chart's default: every namespace)
    assert re.search(r"rbac\s*=\s*\{ namespaced = true \}", tf)


def test_on_kind_only_the_apis_get_the_llm_settings_and_key_and_keep_their_other_volumes():
    # 7b: the model's key reaches api and api-internal only (deploy/terraform/llm.tf); the patch appends (`/-`), so
    # their config sources and Kafka and Elasticsearch CAs stay (a replace dropped them, found while building it)
    def sources(d: dict) -> set:
        return {e.get("configMapRef", e.get("secretRef", {})).get("name")
                for c in pod_of(d)["containers"] for e in c.get("envFrom", [])}
    given = {d["metadata"]["name"] for d in on_kind(*WORKLOADS) if sources(d) & {"llm", "llm-keys"}}
    assert given == API
    for name in API:
        d = kind_object("Deployment", name)
        (c,) = pod_of(d)["containers"]
        order = [e.get("configMapRef", e.get("secretRef", {})).get("name") for e in c["envFrom"]]
        assert order.index("app-config") < order.index("redis-url") < order.index("llm") < order.index("llm-keys"), name
        assert {"kafka-ca", "es-ca", "llm-ca"} <= {v["name"] for v in pod_of(d)["volumes"]}, name
        assert {"kafka-ca", "es-ca", "llm-ca"} <= {m["name"] for m in c["volumeMounts"]}, name
    tf = (ROOT / "deploy/terraform/llm.tf").read_text()
    assert 'target          = { name = "llm-keys" }' in tf and 'name      = "llm"' in tf


def test_on_kind_with_sso_each_app_trusts_its_own_issuer_and_the_dev_login_is_off():
    # invariant 11 on kind (deploy/terraform/auth.tf): the customers' issuer for api, web and admin-web, the staff one
    # for api-internal and operator-web, whose user ids get their own prefix; with sso no dev login anywhere
    tf = (ROOT / "deploy/terraform/auth.tf").read_text()
    m = re.search(r"issuer_of = \{([^}]*)\}", tf)
    assert m
    issuer = dict(re.findall(r"([\w-]+) = \"(\w+)\"", m.group(1)))
    assert issuer == {"api": "default", "web": "default", "admin-web": "default",
                      "api-internal": "staff", "operator-web": "staff"}
    assert 'local.issuer_of[app] == "staff" ? { JWT_SUBJECT_PREFIX = "staff-" }' in tf
    assert 'ALLOW_DEV_LOGIN = "false"' in tf and "auth = var.sso ? local.sso : local.dev" in tf
    # each Deployment reads its own auth ConfigMap, and the base's own values for those settings are removed
    for app in issuer:
        envfrom = kind_object("Deployment", app)["spec"]["template"]["spec"]["containers"][0]["envFrom"]
        assert {"configMapRef": {"name": f"auth-{app}"}} in envfrom, app


def test_the_overlays_deletes_are_exactly_what_kind_leaves_out():
    kept = {(d["kind"], d["metadata"]["name"]) for d in on_kind()}
    base = {(d["kind"], d["metadata"]["name"]) for d in base_docs() if "metadata" in d}
    generators = yaml.safe_load((ROOT / "deploy/k8s/base/kustomization.yaml").read_text())
    base |= {(kind, g["name"]) for key, kind in (("configMapGenerator", "ConfigMap"), ("secretGenerator", "Secret"))
             for g in generators.get(key, [])}
    kept |= {(k, n.rsplit("-", 1)[0]) for k, n in kept if k in ("ConfigMap", "Secret")}   # a generator's hash suffix
    assert deleted_by_the_overlay() == base - kept


def test_on_kind_the_overlay_only_adds_to_a_containers_env_sources():
    # a patch that replaced envFrom instead of appending (`/-`) would drop app-config, redis-url or auth-<app> and
    # leave the app on compose's values: every base source stays, in its order, and the overlay's come after
    base = {(d["kind"], d["metadata"]["name"]): d for d in base_docs() if d.get("kind") in WORKLOADS}
    checked = 0
    for d in on_kind(*WORKLOADS):
        before = base.get((d["kind"], d["metadata"]["name"]))
        if before is None:
            continue
        mine = {c["name"]: c for c in pod_of(before)["containers"]}
        for c in pod_of(d)["containers"]:
            sources = [e.get("configMapRef", e.get("secretRef", {})).get("name") for e in c.get("envFrom", [])]
            had = [e.get("configMapRef", e.get("secretRef", {})).get("name")
                   for e in mine.get(c["name"], {}).get("envFrom", [])]
            assert sources[:len(had)] == had, f"{d['metadata']['name']}/{c['name']}: {had} became {sources}"
            checked += len(had)
    assert checked > 10


def test_every_pod_the_repo_defines_for_kind_passes_pod_security_restricted():
    # kind's namespace enforces "restricted" (deploy/terraform/main.tf), as managed clusters do: a pod that fails it
    # is refused at rollout. The same rules here, statically, for every pod template the base and overlay define
    tf = (ROOT / "deploy/terraform/main.tf").read_text()
    assert re.search(r'"pod-security.kubernetes.io/enforce"\s*=\s*"restricted"', tf)
    docs = on_kind(*WORKLOADS)
    docs += [d for d in yaml.safe_load_all((ROOT / "tests/e2e/oidc_refresh/kind-lb.yaml").read_text())
             if d and d["kind"] in WORKLOADS]
    checked = 0
    for d in docs:
        if d["metadata"].get("namespace") == "monitoring":
            continue
        pod = pod_of(d)
        name = d["metadata"]["name"]
        psc = pod.get("securityContext", {})
        assert psc.get("seccompProfile", {}).get("type") == "RuntimeDefault", name
        assert not any("hostPath" in v for v in pod.get("volumes", [])), name
        for c in pod.get("initContainers", []) + pod["containers"]:
            sc = c.get("securityContext", {})
            assert sc.get("allowPrivilegeEscalation") is False, f"{name}/{c['name']}"
            assert sc.get("capabilities", {}).get("drop") == ["ALL"] and not sc["capabilities"].get("add"), \
                f"{name}/{c['name']}"
            assert psc.get("runAsNonRoot") is True or sc.get("runAsNonRoot") is True, f"{name}/{c['name']}"
        checked += 1
    assert checked > 20


def test_every_pod_the_repo_defines_has_its_own_service_account_and_no_api_token():
    # none of the app's pods calls the Kubernetes API (Reloader and the operators have their own): an account of its
    # own (an identity to grant to later) and no token mounted (security class 13); the namespace's `default`
    # account mounts none either, for any pod that names no account
    sa_docs = list(yaml.safe_load_all((ROOT / "deploy/k8s/base/serviceaccounts.yaml").read_text()))
    accounts = {d["metadata"]["name"]: d for d in sa_docs if d and d["kind"] == "ServiceAccount"}
    # `default` exists in every namespace: kind's Terraform sets it (it can't be created from a manifest)
    tf = (ROOT / "deploy/terraform/main.tf").read_text()
    assert 'resource "kubernetes_default_service_account_v1" "giodat"' in tf
    assert "automount_service_account_token = false" in tf
    docs = [d for f in sorted((ROOT / "deploy/k8s/base").glob("*.yaml")) for d in yaml.safe_load_all(f.read_text())]
    docs += list(yaml.safe_load_all((ROOT / "deploy/k8s/overlays/kind/monitoring.yaml").read_text()))
    for d in docs:
        if not d or d["kind"] not in ("Deployment", "StatefulSet", "Job", "CronJob"):
            continue
        if d["metadata"].get("namespace") == "monitoring":
            continue
        spec = d["spec"]["jobTemplate"]["spec"] if d["kind"] == "CronJob" else d["spec"]
        pod, name = spec["template"]["spec"], d["metadata"]["name"]
        assert pod.get("automountServiceAccountToken") is False, name
        assert pod.get("serviceAccountName") == name and name in accounts, name
        assert accounts[name].get("automountServiceAccountToken") is False, name


def test_on_kind_nothing_in_the_app_namespace_is_reached_unless_a_policy_allows_it():
    # STATUS: kind closer to production, c1: a default-deny for ingress, and every allow names who may connect
    docs = [d for d in yaml.safe_load_all((ROOT / "deploy/k8s/overlays/kind/networkpolicies.yaml").read_text()) if d]
    policies = {d["metadata"]["name"]: d["spec"] for d in docs}
    assert all(d["metadata"]["namespace"] == "giodat" for d in docs)
    deny = policies.pop("default-deny-ingress")
    assert deny == {"podSelector": {}, "policyTypes": ["Ingress"]}
    for name, spec in policies.items():
        if spec["policyTypes"] == ["Egress"]:   # c2: every egress rule names where (no rule open to everywhere)
            assert all(rule.get("to") for rule in spec["egress"]), f"{name}: an egress rule open to everywhere"
            continue
        assert spec["policyTypes"] == ["Ingress"] and spec["ingress"], name
        assert all(rule.get("from") for rule in spec["ingress"]), f"{name}: a rule open to every pod"
    # c2: every app pod is under an egress default-deny (each worker included)
    workers = {d["metadata"]["name"] for d in yaml.safe_load_all((ROOT / "deploy/k8s/base/workers.yaml").read_text())
               if d and d["kind"] == "Deployment" and d["metadata"]["name"].startswith("worker-")}
    denied = set(policies["app-egress-default-deny"]["podSelector"]["matchExpressions"][0]["values"])
    assert workers | {"api", "api-internal", "web", "admin-web", "operator-web", "files-proxy"} <= denied
    # invariant 11: the internal API from the operator console only; ClamAV from the scan stage only
    assert policies["api-internal-from-the-operator-console"]["ingress"] == [
        {"from": [{"podSelector": {"matchLabels": {"app": "operator-web"}}}], "ports": [{"port": 8000}]}]
    assert policies["clamav-from-the-scan-stage"]["ingress"][0]["from"] == [
        {"podSelector": {"matchLabels": {"app": "worker-scan"}}}]
    assert "networkpolicies.yaml" in OVERLAY["resources"]
    # kind's Docker network (the model service, the IdP): one value in both rules, which kind-up.sh checks against
    # the real network before applying
    kind_net = {b["ipBlock"]["cidr"] for d in docs for r in d["spec"].get("egress", []) for b in r.get("to", [])
                if "ipBlock" in b and not b["ipBlock"].get("except")}
    assert len(kind_net) == 1 and "kind's network is" in (ROOT / "deploy/terraform/kind-up.sh").read_text()
    # every pod under the egress deny has its own allows beyond DNS (a forgotten one would be cut off entirely)
    roles = {"api", "api-internal", "web", "admin-web", "operator-web", "files-proxy", "orphan-sweep",
             "s3-event-adapter", "dlq-replay", "artifacts-move"}
    allowed = set()
    for spec in policies.values():
        sel = spec["podSelector"]
        if spec["policyTypes"] == ["Egress"] and spec.get("egress") and "matchExpressions" in sel:
            allowed |= set(sel["matchExpressions"][0]["values"])
    assert roles <= allowed


def test_the_apis_and_web_apps_run_two_copies_that_roll_and_drain_without_dropping_requests():

    # STATUS: kind closer to production, e: what production runs. Two replicas on different nodes, a rollout that never
    # drops below them, a budget no drain can break, and a pause before stopping so no new request reaches a pod that
    # is going (the Service and the ingress drop it first)
    apps = {"api", "api-internal", "web", "admin-web", "operator-web"}
    docs = [d for f in ("api.yaml", "web.yaml") for d in yaml.safe_load_all((ROOT / "deploy/k8s/base" / f).read_text())
            if d and d["kind"] == "Deployment" and d["metadata"]["name"] in apps]
    assert {d["metadata"]["name"] for d in docs} == apps
    budget = re.search(r'LLM_TIMEOUT_S\s*=\s*"(\d+)"', (ROOT / "deploy/terraform/llm.tf").read_text())
    assert budget
    slowest = int(budget.group(1))
    for d in docs:
        name, spec = d["metadata"]["name"], d["spec"]
        pod = spec["template"]["spec"]
        assert spec["replicas"] == 2, name
        rolling = {"type": "RollingUpdate", "rollingUpdate": {"maxUnavailable": 0, "maxSurge": 1}}
        assert spec["strategy"] == rolling, name
        (spread,) = pod["topologySpreadConstraints"]
        assert spread["topologyKey"] == "kubernetes.io/hostname" and spread["whenUnsatisfiable"] == "ScheduleAnyway"
        assert spread["labelSelector"] == {"matchLabels": {"app": name}}, name
        # the pause before SIGTERM, while the edge drops the pod: 5 s was too short when every pod rolls at once (an
        # Argo CD sync on the CPU-capped lab: the upgrade drill's 502s, ADR 59); 15 s is the usual production
        pause = 15
        assert pod["containers"][0]["lifecycle"] == {"preStop": {"sleep": {"seconds": pause}}}, name
        # a request in flight finishes before the pod is killed: the pause plus the slowest one (an ask on the local
        # model: LLM_TIMEOUT_S in llm.tf); the default 30 s cut such asks off mid-rollout
        assert pod.get("terminationGracePeriodSeconds", 30) >= pause + slowest + 5, name
    pdbs = {d["metadata"]["name"]: d["spec"] for d in yaml.safe_load_all(
        (ROOT / "deploy/k8s/base/disruption-budgets.yaml").read_text()) if d}
    assert pdbs == {a: {"minAvailable": 1, "selector": {"matchLabels": {"app": a}}} for a in apps}


def test_on_kind_the_apps_images_come_from_the_lab_registry_and_are_always_pulled():
    # STATUS: kind closer to production, f: the nodes pull the app's images from a registry (deploy/registry), as
    # production does, instead of having them copied in (kind load); a pod start fetches what the tag points to now
    ours = {"giodat", "giodat-web", "giodat-admin-web", "giodat-adapter"}
    images = {i["name"]: i for i in OVERLAY["images"]}
    assert set(images) == ours
    assert all(i["newName"] == f"localhost:5001/{i['name'].split(':')[0]}" for i in images.values())
    runs_ours = 0
    for d in on_kind(*WORKLOADS):   # every container kind runs with one of our images: from the registry, pulled
        pod = pod_of(d)
        for c in pod.get("containers", []) + pod.get("initContainers", []):
            image = c["image"].rsplit(":", 1)[0]   # its tag off (a registry's port stays)
            assert image not in ours, f"{d['metadata']['name']}: {c['image']} not from the lab registry"
            if image.removeprefix("localhost:5001/") in ours:
                runs_ours += 1
                assert c.get("imagePullPolicy") == "Always", f"{d['metadata']['name']}/{c['name']}"
    assert runs_ours > 10
    up = (ROOT / "deploy/terraform/kind-up.sh").read_text()
    assert "docker push" in up and "kind load" not in up and "kind-registry.sh" in up


def test_on_kind_pod_logs_go_to_loki_and_the_collector_reads_no_secrets():
    # STATUS: kind closer to production, i: every pod's logs, kept after the pod is gone, searchable in Grafana
    logging = (ROOT / "deploy/terraform/logging.tf").read_text()
    monitoring = (ROOT / "deploy/terraform/monitoring.tf").read_text()
    assert 'type = "loki"' in monitoring and "http://loki:3100" in monitoring        # Grafana's data source
    assert "http://loki:3100/loki/api/v1/push" in logging                            # Alloy's destination
    # the collector discovers pods and reads their log files: no Secret, ConfigMap or node API (security class 13)
    resources = {r for m in re.findall(r"resources\s*=\s*\[([^\]]*)\]", logging) for r in re.findall(r'"([^"]+)"', m)}
    assert resources == {"pods"} and "nonResourceURLs" not in logging
    # Alloy may reach Loki inside `monitoring`, whose ingress is otherwise its own servers only
    docs = [d for d in yaml.safe_load_all((ROOT / "deploy/k8s/overlays/kind/monitoring.yaml").read_text()) if d]
    (policy,) = [d for d in docs if d["metadata"]["name"] == "monitoring-from-itself-only"]
    allowed = policy["spec"]["ingress"][0]["from"][0]["podSelector"]["matchExpressions"][0]["values"]
    assert "alloy" in allowed


ARGOCD = ROOT / "deploy/terraform/argocd.tf"


def test_on_kind_argo_cd_deploys_the_overlay_from_the_lab_branch_and_terraform_no_longer_applies_it():
    # STATUS: kind closer to production, j (the user's choices: Gitea's `lab` branch, auto-sync, prune, self-heal)
    argo = ARGOCD.read_text()
    assert re.search(r'app_repo\s*=\s*"http://gitea:8080/bach/giodat.git"', argo)
    assert re.search(r"repoURL\s*=\s*local.app_repo", argo)
    assert 'targetRevision = "lab"' in argo and 'path           = "deploy/k8s/overlays/kind"' in argo
    assert re.search(r"automated\s*=\s*\{\s*prune\s*=\s*true,\s*selfHeal\s*=\s*true\s*\}", argo)
    assert "--load-restrictor LoadRestrictionsNone" in argo                 # the overlay reads the repo's config files
    assert 'resource "kustomization_resource"' not in (ROOT / "deploy/terraform/main.tf").read_text()
    assert "kbst/kustomization" not in (ROOT / "deploy/terraform/versions.tf").read_text()   # nothing left of that path


def test_on_kind_argo_cd_may_only_touch_the_apps_namespaces_and_nothing_cluster_wide():
    # a commit to `lab` can't grant itself cluster roles or reach another namespace (security class 2 and 16)
    argo = ARGOCD.read_text()
    (dest,) = re.findall(r"destinations\s*=\s*\[(.*?)\]\n", argo, re.S)
    assert re.search(r'in_kind\s*=\s*"https://kubernetes.default.svc"', argo)
    assert set(re.findall(r'namespace = "([^"]+)"', dest)) == {"giodat", "monitoring"}
    assert re.search(r"clusterResourceWhitelist\s*=\s*\[\]", argo)
    assert re.search(r"sourceRepos\s*=\s*\[local.app_repo\]", argo)


def test_on_kind_the_setup_jobs_are_argo_hooks_migrate_before_the_rollout():
    # a Job deletes itself after a while (ttl): as a plain resource auto-sync would recreate it for ever; as a hook it
    # runs on each sync. In the Sync phase, in waves: what the Jobs need first (wave 0: their service accounts,
    # ConfigMaps, Services, policies), then the hooks (wave 1: Argo waits for them), then every workload (wave 2):
    # migrations before new code rolls out (invariant 16). Not PreSync: that runs before anything is applied, and on a
    # fresh cluster the Jobs waited for service accounts that only the sync makes (2026-11-18)
    jobs = {d["metadata"]["name"]: d["metadata"].get("annotations", {}) for d in on_kind("Job")}
    assert set(jobs) == {"migrate", "init-buckets", "init-es"}
    for name, a in jobs.items():
        assert a.get("argocd.argoproj.io/hook") == "Sync", name
        assert a.get("argocd.argoproj.io/hook-delete-policy") == "BeforeHookCreation", name
        assert a.get("argocd.argoproj.io/sync-wave") == "1", name
    for d in on_kind("Deployment", "StatefulSet", "CronJob"):
        assert d["metadata"].get("annotations", {}).get("argocd.argoproj.io/sync-wave") == "2", d["metadata"]["name"]
    assert "hook: PreSync" not in OVERLAY_FILE.read_text()


def test_kind_up_deploys_by_a_write_back_commit_to_lab_with_the_image_digests():
    up = (ROOT / "deploy/terraform/kind-up.sh").read_text()
    deploy = (ROOT / "deploy/terraform/kind-deploy.sh").read_text()
    assert "kind-deploy.sh dev" in up and "rollout restart $apps" not in up   # a new digest rolls the app's pods
    assert "commit-tree" in deploy and "refs/heads/lab" in deploy and "--force-with-lease" in deploy
    assert "digest: $digest" in deploy
    # every build pushes new layers: the replaced builds are deleted, after the sync succeeded (a failed one keeps the
    # running release's images)
    assert deploy.index("garbage-collect --delete-untagged") > deploy.index("Succeeded Synced Healthy")


def test_the_upgrade_drill_rolls_back_to_the_previous_release_then_forward_under_signed_in_traffic():
    # STATUS: kind closer to production, g. Invariant 16: the previous release's code runs against this release's
    # schema (migrations are expand-only), then this one rolls in; no request may fail
    drill = (ROOT / "deploy/terraform/kind-upgrade-drill.sh").read_text()
    assert "kind-traffic.py" in drill and "Bearer" not in drill and "token" in drill   # the reads, signed in
    back, forward = drill.index("kind-deploy.sh previous"), drill.index("kind-up.sh")
    assert back < forward
    # forward even after a failed rollback: kind always ends on this tree
    assert "rolling forward anyway" in drill and 'if [ "$status" -eq 0 ]; then' not in drill
    assert '"$tmp/token-drill-peer" &' in drill                              # files: an argument shows in ps
    # writes too (ADR 69): a second user uploads through the storage forward and shares with a third; every write
    # must end indexed
    assert "kind_forward giodat seaweedfs-s3 8333 8333" in drill and "kind_stop_forwards" in drill
    assert drill.index('kind_wait "storage') < drill.index("kind-traffic.py")   # the forward answers first
    assert all(f"$tmp/token-{u}" in drill for u in ("drill", "drill-writer", "drill-peer"))
    assert "kind_jwt_secret" in drill   # a sealed OpenBao stops it (kind-lib.sh: its own test)
    # this tree's images are built before the traffic: a build on the same machine starved the pods mid-rollout
    build = "docker build -q --label com.docker.compose.project=giodat-dev -t giodat:dev ."
    assert drill.index(build) < drill.index("kind-traffic.py")
    up = (ROOT / "deploy/terraform/kind-up.sh").read_text()   # the same builds, or kind-up finds nothing cached
    assert build in up and "docker compose build -q web admin-web s3-event-adapter" in up
    assert "docker compose build -q web admin-web s3-event-adapter" in drill
    # /readyz's 503 is a pod leaving the rotation on purpose, not a failed request: the traffic never counts it
    traffic = (ROOT / "deploy/terraform/kind-traffic.py").read_text()
    paths = re.findall(r'\("[a-z.]+", "(/[^"]*)"', traffic)
    assert "/healthz" in paths and "/readyz" not in paths
    assert "kind-upgrade-drill:" in (ROOT / "Makefile").read_text()
    # "the previous release" is exact: the newest release tag on Gitea's main (README "Releasing"), main before any
    assert "git fetch -q --tags origin" in drill
    assert "--merged origin/main --sort=-v:refname" in drill and "previous=${previous:-origin/main}" in drill


def test_on_kind_kube_proxy_runs_in_nftables_mode():
    # iptables-nft can't enlarge its netlink buffer in rootless Docker (SO_SNDBUFFORCE refused, no fallback): past
    # ~300 NAT rules every sync failed "Message too long" and new Services got no routes (2026-11-18). nft falls back
    kind = yaml.safe_load((ROOT / "deploy/terraform/kind.yaml").read_text())
    assert kind["networking"]["kubeProxyMode"] == "nftables"                # new clusters
    assert "mode: nftables" in (ROOT / "deploy/terraform/kind-up.sh").read_text()   # and the existing one


def test_the_apis_liveness_restarts_a_hung_process_not_a_slow_one():
    # the upgrade drill (ADR 59): on a busy machine a new API pod answered /healthz slower than the default 1 s,
    # was restarted while serving, and with the old pods retiring no API pod was left: 502s. Liveness waits 5 s per
    # check and starts only after the pod has started (a startup probe gives it 60 s)
    for d in yaml.safe_load_all((ROOT / "deploy/k8s/base/api.yaml").read_text()):
        if not d or d["kind"] != "Deployment":
            continue
        c = d["spec"]["template"]["spec"]["containers"][0]
        assert c["livenessProbe"]["httpGet"]["path"] == "/healthz" and c["livenessProbe"]["timeoutSeconds"] >= 5
        startup = c["startupProbe"]
        assert startup["httpGet"]["path"] == "/healthz"
        assert startup["periodSeconds"] * startup["failureThreshold"] >= 60, d["metadata"]["name"]


def test_on_kinds_elasticsearch_the_disk_watermarks_are_free_space_not_percentages():
    # kind's ES sees the host's whole shared disk: at 85% of a 295 GB disk it refused a replica with 26 GB free, and
    # at 95% it would make the index read-only (ADR 60)
    es = (ROOT / "deploy/terraform/elasticsearch.tf").read_text()
    for mark in ("low", "high", "flood_stage"):
        assert re.search(rf'"cluster.routing.allocation.disk.watermark.{mark}"\s*=\s*"\d+gb"', es), mark
    # a replica wherever there's a second node, none on a single one (compose; kind since k's revert)
    index = json.loads((ROOT / "es/chunks-index.json").read_text())["settings"]
    assert index.get("auto_expand_replicas") == "0-1" and "number_of_replicas" not in index


def test_kinds_node_caps_stay_within_26_gb_and_5_cpus():
    limits = (ROOT / "deploy/terraform/kind-limits.sh").read_text()
    rows = [line.split() for line in limits.split('limits="')[1].split('"')[0].splitlines()]
    assert sum(int(mib) for _, mib, _ in rows) <= 26 * 1024 and sum(float(c) for _, _, c in rows) <= 5


def test_kind_up_cleans_the_labs_build_leftovers_with_flags_docker_29_has():
    # Docker 29 dropped `builder prune --keep-storage`: kind-up's prune did nothing like it said, and the build cache
    # grew to 30 GB on a 94% full disk (2026-11-18). Cache unused for two days goes (the package download caches the
    # builds use every time stay: the slow link), and the dangling images of the lab's own compose projects
    up = (ROOT / "deploy/terraform/kind-up.sh").read_text()
    assert "--keep-storage" not in up and "--keep-storage" not in (ROOT / "deploy/terraform/README.md").read_text()
    assert "docker builder prune -f --filter until=48h" in up
    assert "for p in giodat-dev giodat-previous; do" in up and 'label=com.docker.compose.project=$p' in up
    # plain `docker build`s get the lab's label too, or their replaced images escape that filter
    drill = (ROOT / "deploy/terraform/kind-upgrade-drill.sh").read_text()
    for line in re.findall(r"docker build [^\n]*", up + drill):
        assert re.search(r"--label com.docker.compose.project=giodat-(dev|previous) ", line), line


def test_kind_up_removes_the_images_no_container_uses_from_the_nodes():
    # every kind-up has the nodes pull the new digests from the lab registry and the replaced ones stayed: 17-21 GB per
    # node, 32 GB freed by pruning them (2026-11-18). The kubelet's own image GC watches the host's disk, which kind
    # can't empty. Images a pod needs later come back from the lab registry or the pull-through caches (no internet)
    up = (ROOT / "deploy/terraform/kind-up.sh").read_text()
    assert "crictl rmi --prune" in up and "import-" not in up        # the old `kind load` recipe went with it


def test_on_kind_the_overload_probe_runs_through_the_edge_too():
    # `make kind-e2e ARGS=load-probe` goes through a port-forward: one API pod, no Traefik. The edge variant meets the
    # overload as users do: HTTPS through Traefik to both replicas, the lab CA verified, the same probe
    probe = (ROOT / "deploy/terraform/kind-load-probe.sh").read_text()
    assert "E2E_API_URL=https://api.giodat.test:8088" in probe and "REQUESTS_CA_BUNDLE=" in probe
    assert "runpy.run_path('tests/e2e/load_probe.py'" in probe and "edge-429" in probe   # the app's probe, the edge's
    # the setup's uploads go to storage's port-forward: it must answer first (a race lost on a busy machine)
    assert probe.index('kind_wait "storage\'s port-forward"') < probe.index("runpy.run_path")
    assert "kind-load-probe:" in (ROOT / "Makefile").read_text()


def test_on_kind_the_edge_limits_each_address_before_the_api_does():
    # coarse, cheap limits at the edge (Traefik), above the app's own per-IP ones (1200/min, burst 200) so those still
    # decide; the per-user and per-tenant limits and auth stay in the app (invariants 3, 4, 8)
    docs = [d for d in yaml.safe_load_all((ROOT / "deploy/k8s/overlays/kind/edge-middlewares.yaml").read_text()) if d]
    mw = {d["metadata"]["name"]: d["spec"] for d in docs if d["kind"] == "Middleware"}
    assert mw["edge-ratelimit"]["rateLimit"]["average"] * 60 > 1200 and mw["edge-ratelimit"]["rateLimit"]["burst"] > 200
    assert mw["edge-inflight"]["inFlightReq"]["amount"] >= 64        # the overload probe's connections pass
    # created before the Ingress names them (Argo's sync waves): else Traefik drops the routes until they exist (2 s of
    # "middleware does not exist" at the first deploy, 2026-11-18)
    assert all(int(d["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"]) < 0 for d in docs)
    assert "edge-middlewares.yaml" in OVERLAY["resources"]
    annotations = kind_object("Ingress", "public")["metadata"]["annotations"]
    used = annotations["traefik.ingress.kubernetes.io/router.middlewares"].split(",")
    assert sorted(used) == sorted(f"giodat-{n}@kubernetescrd" for n in mw)
    assert 'group = "traefik.io", kind = "Middleware"' in (ROOT / "deploy/terraform/argocd.tf").read_text()
    # the lab's own traffic (the rollout check, the upgrade drill) comes from one address: its rate stays under the
    # edge's average however fast the stack answers (2 connections per target, each at most 1/pause per second)
    traffic = (ROOT / "deploy/terraform/kind-traffic.py").read_text()
    pauses = [float(p) for p in re.findall(r'\("[a-z.]+", "/[^"]*", (?:True|False), ([0-9.]+)\)', traffic)]
    write_every = re.search(r"^WRITE_EVERY_S = ([0-9.]+)", traffic, re.M)   # the writer: 7 API calls a cycle
    assert pauses and write_every
    assert sum(2 / p for p in pauses) + 7 / float(write_every.group(1)) < mw["edge-ratelimit"]["rateLimit"]["average"]


def test_on_kind_each_postgres_cluster_archives_under_its_own_generation():
    # Barman refuses to archive into another cluster's history ("Expected empty archive"): a cluster built fresh or
    # restored writes under a new server name, the old ones stay restorable (CNPG's practice; 2026-11-18's rebuild)
    pg = (ROOT / "deploy/terraform/postgres.tf").read_text()
    assert re.search(r'serverName\s*=\s*"giodat-pg-\$\{var\.pg_backup_generation\}"', pg)
    assert 'variable "pg_backup_generation"' in (ROOT / "deploy/terraform/variables.tf").read_text()
    drill = (ROOT / "deploy/terraform/kind-restore-drill.sh").read_text()
    assert "serverName: giodat-pg}" not in drill and "serverName: $server" in drill   # the live cluster's, read


def test_both_web_apps_run_next_16_with_a_proxy_on_the_node_runtime():
    # Next 16 (2026-11-19; Next 15 bundled a PostCSS with open advisories): middleware.ts is proxy.ts, which
    # always runs on the Node.js runtime, the one invariant 15 needs (the proxy and the pages share one OIDC refresh
    # cache per process); no runtime setting to get wrong, no middleware.ts left to run on the edge
    for app in ("web", "admin-web"):
        d = ROOT / "apps" / app
        pkg = json.loads((d / "package.json").read_text())
        assert pkg["dependencies"]["next"].lstrip("^~").startswith("16."), app
        assert (d / "proxy.ts").exists() and not (d / "middleware.ts").exists(), app
        assert "runtime:" not in (d / "proxy.ts").read_text(), app   # no runtime setting: Node, always
    root = json.loads((ROOT / "package.json").read_text())
    assert root["devDependencies"]["@next/eslint-plugin-next"].lstrip("^~").startswith("16."), "eslint's Next rules"


KIND_SCRIPTS = ("kind-e2e", "kind-load-ingest", "kind-load-probe", "kind-upgrade-drill", "kind-oidc-refresh-check",
                "kind-rollout-check", "kind-deploy", "kind-restore-drill")


def test_the_kind_scripts_reach_the_lab_through_one_library():
    # one place for the port-forwards, the readiness waits, the JWT secret and the edge CA (the architecture
    # review of 2026-11-19, item 3): a fix there reaches every script
    for name in KIND_SCRIPTS:
        script = (ROOT / f"deploy/terraform/{name}.sh").read_text()
        assert re.search(r'^\. (deploy/terraform/|"\$\(dirname "\$0"\)/)kind-lib\.sh"?$', script, re.M), name
        # no set -e: `|| exit 1` is what stops the script when there is no secret
        assert all(m == "$(kind_jwt_secret) || exit 1" for m in re.findall(r"\$\(kind_jwt_secret\)[^\n]*", script)), \
            name
        own = r"port-forward\s+\"?svc/|bao kv get|giodat-edge-ca|^k\(\)|--context kind-lab -n (giodat|argocd) "
        assert not re.search(own, script, re.M), name


def _kind_lib(tmp_path, call: str, docker_prints: str) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "docker").write_text(f"#!/bin/sh\necho 'docker: its own error' >&2\nprintf '%s' '{docker_prints}'\n")
    (bin_dir / "docker").chmod(0o755)
    env_file = tmp_path / ".config/giodat/openbao/env"
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_text("export BAO_TOKEN=test\n")
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "HOME": str(tmp_path)}
    return subprocess.run(["sh", "-c", f". deploy/terraform/kind-lib.sh; {call}"], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=30)


def test_a_sealed_openbao_stops_a_kind_script_instead_of_an_empty_token(tmp_path):
    # code audit 2026-11-19, 3: an empty secret signed every e2e token with "": a wall of 401s, not the cause
    sealed = _kind_lib(tmp_path, "kind_jwt_secret", "")
    assert sealed.returncode != 0 and sealed.stdout == "" and "sealed?" in sealed.stderr
    assert "docker: its own error" in sealed.stderr   # the cause too, not only the guess
    unsealed = _kind_lib(tmp_path, "kind_jwt_secret", "s3cret")
    assert unsealed.returncode == 0 and unsealed.stdout == "s3cret"
    gave_up = _kind_lib(tmp_path, "kind_wait 'the thing' 2 0 false", "")
    assert gave_up.returncode != 0 and "the thing never came up" in gave_up.stderr
    # sh has no locals: the library's own variables must not overwrite a caller's
    kept = _kind_lib(tmp_path, "i=7 secret=mine; kind_wait x 2 0 false; kind_jwt_secret >/dev/null; echo $i $secret",
                     "s")
    assert kept.stdout.split() == ["7", "mine"]


def test_each_consumer_worker_is_wired_launched_and_allowed_from_one_table(container, settings, capsys):
    # Topics.consumers is the one table (the architecture review of 2026-11-19, item 4): the CLI offers exactly its
    # workers, the container wires each to its topic, the retrier may send to exactly those topics, the reconciler
    # re-sends a stage's files to its worker's topic, and each worker's Kafka login may read its own topic and no other
    import pytest

    from giodat.__main__ import main
    from giodat.domain import STAGE_INPUT
    consumers = settings.topics.consumers
    with pytest.raises(SystemExit):
        main(["worker", "no-such-worker"])
    offered = re.search(r"choose from (.*)\)", capsys.readouterr().err)
    assert offered and set(re.findall(r"[\w-]+", offered.group(1))) == set(consumers)
    c = container(settings)
    assert {name: c.stage(name)[0] for name in consumers} == consumers
    assert settings.stage_topics == frozenset(consumers.values())
    assert c.reconciler._stage_topics() == {status: consumers[s] for s, status in STAGE_INPUT.items()}
    # launched: compose runs each one, under its own Kafka login (kind: the next test)
    for name, topic in consumers.items():
        acls = KAFKA["users"][f"giodat-{name}"]
        assert {a["name"] for a in acls if a["type"] == "topic" and "Read" in a["operations"]} == {topic}, name
        service = COMPOSE[f"worker-{name}"]
        assert service["command"] == ["python", "-m", "giodat", "worker", name], name
        assert service["environment"]["KAFKA_USERNAME"] == f"giodat-{name}", name


def test_on_kind_each_consumer_worker_runs_under_its_own_kafka_login(settings):
    workers = {d["metadata"]["name"]: pod_of(d)["containers"][0] for d in on_kind("Deployment")}
    for name in settings.topics.consumers:
        c = workers[f"worker-{name}"]
        assert c["command"] == ["python", "-m", "giodat", "worker", name], name
        assert {e["name"]: e.get("value") for e in c["env"]}["KAFKA_USERNAME"] == f"giodat-{name}", name


def test_kind_e2e_forwards_only_once_every_deployment_has_settled():
    # right after make kind-up the browser suite failed twice (2026-11-24): pods started while it ran, a second
    # rollout after the first (Reloader restarting what a refreshed Secret feeds); a forward is bound to one pod and
    # dies with it. Before forwarding, every Deployment must be fully rolled out and unchanged for a while
    e2e = (ROOT / "deploy/terraform/kind-e2e.sh").read_text()
    assert e2e.index("kind_settled") < e2e.index("kind_forward giodat")
    lib = (ROOT / "deploy/terraform/kind-lib.sh").read_text()
    body = lib[lib.index("kind_settled() {"):]
    body = body[:body.index("\n}\n")]
    for field in ("metadata.generation", "status.observedGeneration", "status.updatedReplicas",
                  "status.availableReplicas", "spec.replicas", "status.replicas}", "deletionTimestamp"):
        assert field in body, field   # rolled out, and no pod of an old rollout still going
    assert "KIND_SETTLE_S" in body     # unchanged for that long (default in the function)


def test_kind_e2e_warms_the_model_before_its_suites_through_the_path_the_gateway_lets_through():
    # a cold model's first answer took 75-90 s, past web-e2e's 45 s, and starved the lab (2026-11-23)
    e2e = (ROOT / "deploy/terraform/kind-e2e.sh").read_text()
    assert e2e.index("kind_warm_model") < e2e.index('make "$t"')
    lib = (ROOT / "deploy/terraform/kind-lib.sh").read_text()
    body = lib[lib.index("kind_warm_model() {"):lib.index("kind_llm_timeout() {")]
    gateway = " ".join(p.read_text() for p in (ROOT / "deploy/llm").glob("*.conf"))
    allowed = set(re.findall(r"location = (/\S+)", gateway))
    path = re.search(r'"(/api/\w+)"', body)
    assert allowed and path and path.group(1) in allowed


def test_every_local_chart_is_applied_when_its_files_change():
    """The helm provider upgrades a release when its chart's version or its values change, not its files: each local
    chart's files are hashed into its release's values (main.tf's chart_files), so a template change is applied."""
    charts = {p.name for p in (ROOT / "deploy/terraform/charts").iterdir() if p.is_dir()}
    assert 'fileset("${path.module}/charts", "*/Chart.yaml")' in (ROOT / "deploy/terraform/main.tf").read_text()
    tf = "\n".join(p.read_text() for p in sorted((ROOT / "deploy/terraform").glob("*.tf")))
    releases = re.findall(r'resource "helm_release" "\w+" \{(.*?)\n\}', re.sub(r"#.*", "", tf), re.S)
    used = {}
    for body in releases:
        chart = re.search(r'chart\s*=\s*"\$\{path\.module\}/charts/([^"]+)"', body)
        if chart:
            used[chart.group(1)] = body
    assert set(used) == charts
    for name, body in used.items():
        assert f'chartFiles = local.chart_files["{name}"]' in body, name


def test_on_kind_the_storage_identities_template_takes_any_identity_name():
    # ESO's Go template read each identity's key as `.<name>`, which can't parse a name with a hyphen
    # (`artifacts-move`): ESO failed to render seaweedfs-identities for hours and the cluster kept the old Secret
    # (2026-11-24). `index . "<name>"` takes any name
    chart = (ROOT / "deploy/terraform/charts/secrets/templates/secrets.yaml").read_text()
    assert '{{ "{{" }} index . {{ $i.name | quote }} | toJson {{ "}}" }}' in chart
    assert ".{{ $i.name }}" not in chart



def test_on_kind_the_artifacts_move_reaches_only_storage_and_dns():
    # ADR 70/71: the one-off move holds a key that can list and delete in the clean bucket: no database, no Kafka,
    # nothing but the storage gateway, besides what every app pod gets from the default deny (DNS, Jaeger's OTLP).
    # Every egress rule a policy gives it names its ports, and each port only its own destination
    allowed = {53: [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "kube-system"}},
                     "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}}}],
               4318: [{"podSelector": {"matchLabels": {"app": "jaeger"}}}],
               8333: [{"podSelector": {"matchLabels": {"app.kubernetes.io/name": "seaweedfs",
                                                        "app.kubernetes.io/component": "s3"}}}]}

    labels = kind_object("CronJob", "artifacts-move")["spec"]["jobTemplate"]["spec"]["template"]["metadata"]["labels"]

    def selects(sel: dict) -> bool:   # Kubernetes' label selector, evaluated against the move pod's own labels
        ops = {"In": lambda e: labels.get(e["key"]) in e["values"],
               "NotIn": lambda e: labels.get(e["key"]) not in e["values"],
               "Exists": lambda e: e["key"] in labels, "DoesNotExist": lambda e: e["key"] not in labels}
        return (all(labels.get(k) == v for k, v in sel.get("matchLabels", {}).items())
                and all(ops[e["operator"]](e) for e in sel.get("matchExpressions", [])))
    rules = [r for d in on_kind("NetworkPolicy") if selects(d["spec"]["podSelector"])
             and "Egress" in d["spec"]["policyTypes"] for r in d["spec"].get("egress", [])]
    assert rules
    for r in rules:
        ports = {p.get("port") for p in r.get("ports", [])}
        assert len(ports) == 1 and ports <= set(allowed), r      # no all-ports rule, no mixed rule
        assert not any("endPort" in p for p in r["ports"]), r   # no port ranges
        assert r.get("to") == allowed[ports.pop()], r            # never "to everyone"
    assert any(r.get("to") == allowed[8333] for r in rules)
