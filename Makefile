.PHONY: release kind-up kind-e2e kind-load-ingest kind-oidc-refresh-check kind-rollout-check kind-restore-drill kind-upgrade-drill kind-load-probe up down test lint typecheck check e2e search-eval load-ingest load-probe oidc-refresh-check ollama-seed logs web-test web-e2e admin-e2e alerts-test lock migrate hooks
kind-up:       # the dev stack (kind, ADR 56): build, push to the lab registry, clean, apply (asks; AUTO_APPROVE=1
               # doesn't), push this tree as `lab` and wait for Argo CD's sync (deploy/terraform/SETUP.md: a new machine)
	deploy/terraform/kind-up.sh
kind-e2e:      # the stack tests against kind, through port-forwards (stopped however it ends); other targets the same
	deploy/terraform/kind-e2e.sh $(ARGS)   # way: make kind-e2e ARGS="search-eval load-probe"
kind-load-ingest:  # load-ingest on kind: compose's load settings in app-config for the run, then back; ~20 min
	deploy/terraform/kind-load-ingest.sh
kind-oidc-refresh-check:  # oidc-refresh-check on kind (needs TF_VAR_sso=true applied): two web pods, a balancer; ~4 min
	deploy/terraform/kind-oidc-refresh-check.sh
kind-rollout-check:  # the APIs and web apps restart under traffic through the ingress: no request may fail; ~5 min
	deploy/terraform/kind-rollout-check.sh
kind-restore-drill:  # Postgres restored from the backups outside the cluster into a new cluster, its rows compared
	deploy/terraform/kind-restore-drill.sh
kind-load-probe:  # the overload probe through the edge (HTTPS, Traefik, both API replicas): 429/503 fast, never 500;
                  # then the edge's own limit must answer a /healthz flood with Traefik's 429; ~4 min
	deploy/terraform/kind-load-probe.sh
kind-upgrade-drill:  # back to the previous release's images (PREVIOUS=<ref>, default the newest release tag), then this tree, under traffic
	PREVIOUS=$(PREVIOUS) deploy/terraform/kind-upgrade-drill.sh
up: lock       # compose: the second stack (its own features, CI, before a release)
	docker compose up -d --build
	docker compose restart pgbouncer   # it would keep a recreated Postgres's old address (pgbouncer.ini)
down:
	docker compose down -v
test:          # against Postgres (a temporary database: TEST_DATABASE_URL, local binaries or Docker; ADR 65)
	uv run pytest tests/unit tests/integration
lint:          # ruff (rules in pyproject.toml); `uv run ruff check --fix ...` fixes import order etc.
	uv run ruff check giodat tests adapter deploy
typecheck:     # ty (pre-1.0; version pinned by uv.lock)
	uv run ty check
check: lint typecheck test
release:       # cut a release of main (pushed, clean): CHANGELOG.md + an annotated vYYYY.MM.N tag, locally; prints the push
	python3 deploy/release.py

hooks:         # the pre-push hook (.githooks/pre-push): lint, types and the unit tests before main is pushed
	git config core.hooksPath .githooks
e2e:
	E2E_API_URL=http://localhost:8000 uv run pytest tests/e2e -m e2e   # needs the stack; no sudo
# one shell (backslashes): the trap brings back the normal settings however it ends (done, failed start, Ctrl-C)
load-ingest:    # behaviour under load (STATUS): a backlog past STUCK_AFTER_S x MAX_STAGE_ATTEMPTS ends ready; ~20 min, not a test
	trap 'docker compose up -d' EXIT; trap 'exit 130' INT TERM; \
	docker compose -f docker-compose.yml -f docker-compose.load.yml up -d --build && \
	E2E_API_URL=http://localhost:8000 PYTHONPATH=tests/e2e:tests:. uv run python tests/e2e/load_ingest.py

load-probe:     # behaviour under load (STATUS): overloaded search/ask answer 429/503 fast, never 500 or time out; ~2 min
	LLM_TIMEOUT_S=$${LLM_TIMEOUT_S:-$$(docker compose exec -T api printenv LLM_TIMEOUT_S 2>/dev/null || echo 30)} \
	  E2E_API_URL=http://localhost:8000 PYTHONPATH=tests/e2e:tests:. uv run python tests/e2e/load_probe.py

oidc-refresh-check:  # two web app instances behind a balancer keep an SSO user signed in (OIDC refresh via Redis); ~4 min
	tests/e2e/oidc_refresh/run.sh

# the container has no internet: copy one model the host's Ollama pulled (its manifest and the blobs it lists)
OLLAMA_STORE ?= /usr/share/ollama/.ollama/models
OLLAMA_MODEL ?= ministral-3:3b
ollama-seed:    # ask with a local model (docker-compose.ollama.yml): put the host's model into the container's volume
	docker compose -f docker-compose.yml -f docker-compose.ollama.yml create ollama
	docker run --rm --user 0 --entrypoint python -v $(OLLAMA_STORE):/src:ro -v $(CURDIR)/deploy:/seed:ro \
	  -v giodat-dev_ollama-models:/root/.ollama giodat-dev-api /seed/ollama_seed.py /src /root/.ollama/models $(OLLAMA_MODEL)

search-eval:    # keyword vs vector vs hybrid on a fixed corpus (EN + DE); needs the stack, ~2 min
	E2E_API_URL=http://localhost:8000 PYTHONPATH=tests/e2e:tests:. uv run python tests/e2e/search_quality.py
logs:
	docker compose logs -f api worker-finalizer worker-scan worker-extract worker-index
web-test:
	npm install && npm test && npm run typecheck && npm run lint   # all JS workspaces (lint: ESLint, eslint.config.mjs)
web-e2e:
	cd apps/web && npx playwright install chromium && npm run e2e   # needs `make up`
alerts-test:   # unit tests for observability/alerts.yml (promtool from the Prometheus image)
	docker run --rm -v "$(CURDIR)/observability:/obs:ro" --entrypoint promtool prom/prometheus:v2.54.1@sha256:f6639335d34a77d9d9db382b92eeb7fc00934be8eae81dbc03b31cfe90411a94 test rules /obs/alerts.test.yml
admin-e2e:
	cd apps/admin-web && npx playwright install chromium && npm run e2e   # needs `make up`
migrate:       # apply pending migrations to the compose database
	docker compose run --rm migrate

# ---------------------------------------------------------------- dependency locks
# Builds install exactly what these files pin. They're regenerated when their
# inputs change (make compares timestamps), with the tools in containers so
# nothing needs installing locally. Commit the results.
UV_IMAGE   := ghcr.io/astral-sh/uv:0.11.32-python3.14-trixie-slim@sha256:c2971e36c3f826c5d0c59f009ecc5c2c5e90fe2ad2087d258b711cb7a453697f  # same uv and Python as CI and the images
NODE_IMAGE := node:22.23.5-alpine@sha256:f4081a5ddded4f76ddd2ae8cc37b3d817926871c64b11b8f684be2a588a7792d  # the web apps' (apps/*/Dockerfile)
# under sudo, write the files as the real user, not root
AS_ME      := --user $(or $(SUDO_UID),$(shell id -u)):$(or $(SUDO_GID),$(shell id -g)) -e HOME=/tmp -e UV_CACHE_DIR=/tmp/uv -e npm_config_cache=/tmp/npm

lock: uv.lock package-lock.json adapter/requirements.txt

uv.lock: pyproject.toml
	docker run --rm $(AS_ME) -v "$(CURDIR)":/src -w /src $(UV_IMAGE) uv lock

package-lock.json: package.json packages/shared/package.json apps/web/package.json apps/admin-web/package.json
	docker run --rm $(AS_ME) -v "$(CURDIR)":/src -w /src $(NODE_IMAGE) \
	  npm install --package-lock-only --ignore-scripts --no-audit --no-fund

adapter/requirements.txt: adapter/requirements.in
	docker run --rm $(AS_ME) -v "$(CURDIR)/adapter":/src -w /src $(UV_IMAGE) \
	  uv pip compile requirements.in -o requirements.txt --generate-hashes --python-version 3.14 --only-binary :all:
