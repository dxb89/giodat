.PHONY: up down test test-fast e2e logs web-test web-e2e admin-e2e alerts-test lock migrate
up: lock
	docker compose up -d --build
down:
	docker compose down -v
test:          # memory + Postgres backends (temporary Postgres: TEST_DATABASE_URL, local binaries or Docker)
	uv run pytest tests/unit tests/integration
test-fast:     # in-memory backend only
	SEARCHSVC_TEST_BACKENDS=memory uv run pytest tests/unit tests/integration
e2e:
	E2E_API_URL=http://localhost:8000 uv run pytest tests/e2e -m e2e   # needs the stack; no sudo
logs:
	docker compose logs -f api worker-finalizer worker-scan worker-extract worker-index
web-test:
	npm install && npm test && npm run typecheck   # all JS workspaces
web-e2e:
	cd apps/web && npx playwright install chromium && npm run e2e   # needs `make up`
alerts-test:   # unit tests for observability/alerts.yml (promtool from the Prometheus image)
	docker run --rm -v "$(CURDIR)/observability:/obs:ro" --entrypoint promtool prom/prometheus:v2.54.1 test rules /obs/alerts.test.yml
admin-e2e:
	cd apps/admin-web && npx playwright install chromium && npm run e2e   # needs `make up`
migrate:       # apply pending migrations to the compose database
	docker compose run --rm migrate

# ---------------------------------------------------------------- dependency locks
# Builds install exactly what these files pin. They're regenerated when their
# inputs change (make compares timestamps), with the tools in containers so
# nothing needs installing locally. Commit the results.
UV_IMAGE   := ghcr.io/astral-sh/uv:0.11.32-python3.12-bookworm-slim
NODE_IMAGE := node:22-alpine
AS_ME      := --user $(shell id -u):$(shell id -g) -e HOME=/tmp -e UV_CACHE_DIR=/tmp/uv -e npm_config_cache=/tmp/npm

lock: uv.lock package-lock.json adapter/requirements.txt

uv.lock: pyproject.toml
	docker run --rm $(AS_ME) -v "$(CURDIR)":/src -w /src $(UV_IMAGE) uv lock

package-lock.json: package.json packages/shared/package.json apps/web/package.json apps/admin-web/package.json
	docker run --rm $(AS_ME) -v "$(CURDIR)":/src -w /src $(NODE_IMAGE) \
	  npm install --package-lock-only --ignore-scripts --no-audit --no-fund

adapter/requirements.txt: adapter/requirements.in
	docker run --rm $(AS_ME) -v "$(CURDIR)/adapter":/src -w /src $(UV_IMAGE) \
	  uv pip compile requirements.in -o requirements.txt --generate-hashes --python-version 3.12
