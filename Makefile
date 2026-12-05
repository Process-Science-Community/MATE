.DEFAULT_GOAL := help
.PHONY: image-api image-web image-smoke ci check-changed ci-plan ci-static ci-api ci-pg ci-modules ci-web ci-jvm help install checkenv preflight dev api web lite reset e2e new widget modules validate up down build test jvm typecheck fmt clean codegen docs deploy deploy-validate deploy-dryrun deploy-tools

# Tab indentation is required for Make recipes.

# Dev API port. Override with `make dev PORT=8001`.
PORT ?= 8000
# Lite dev mode (`make lite`): web port and the module allowlist (comma-separated ids).
WEB_PORT ?= 3000
MODULES ?=

help: ## Show this help
	@awk 'BEGIN {FS = ":.*##"; printf "\nMate – common tasks\n\n"} /^[a-zA-Z0-9_-]+:.*?##/ { printf "  \033[36m%-16s\033[0m %s\n", $$1, $$2 }' $(MAKEFILE_LIST)

install: ## Resolve all deps (uv + pnpm)
	uv sync --extra dev
	pnpm install

checkenv: ## Validate the root environment file before starting Docker
	@sh ./scripts/check-local-env.sh true

preflight: ## Validate local env, free $(PORT), and reap stale workers
	@sh ./scripts/check-local-env.sh
	@pids=$$(lsof -nP -tiTCP:$(PORT) -sTCP:LISTEN 2>/dev/null); \
	if [ -n "$$pids" ]; then echo "preflight: freeing :$(PORT) (pids $$pids)"; kill -9 $$pids 2>/dev/null || true; fi
	@pkill -9 -f "uvicorn mate.api.main" 2>/dev/null || true
	@pkill -9 -f "$(CURDIR)/.venv/bin/python -c from multiprocessing" 2>/dev/null || true
	@true

dev: preflight ## Run the API and the web dev server together (no docker)
	uv run alembic -c apps/api/alembic.ini upgrade head
	@set -a; . ./.env; set +a; \
	trap 'kill 0' INT; \
	(SSE_DRAIN_SPREAD_S=0 uv run uvicorn mate.api.main:app --reload --reload-dir apps/api/src --reload-dir packages/module-sdk-py/src --app-dir apps/api/src --host 127.0.0.1 --port $(PORT) --timeout-graceful-shutdown 3) & \
	(cd apps/web && pnpm dev) & \
	wait

api: preflight ## Run only the API (with --reload)
	uv run alembic -c apps/api/alembic.ini upgrade head
	SSE_DRAIN_SPREAD_S=0 uv run uvicorn mate.api.main:app --reload --reload-dir apps/api/src --reload-dir packages/module-sdk-py/src --app-dir apps/api/src --host 127.0.0.1 --port $(PORT) --timeout-graceful-shutdown 3

web: preflight ## Run only the web dev server
	set -a; . ./.env; set +a; cd apps/web && pnpm dev

lite: ## Low-memory native stack, no .env needed: make lite [MODULES=a,b] [PORT=] [WEB_PORT=]
	@MODULES="$(MODULES)" PORT="$(PORT)" WEB_PORT="$(WEB_PORT)" bash ./scripts/lite.sh

reset: ## Wipe the lite stack's data (data/lite only)
	rm -rf data/lite

e2e: ## Playwright check that the Studio matches the module page (scaffolds a throwaway module)
	bash scripts/e2e-studio.sh

new: ## Scaffold modules/<ID>: make new ID=my_module [PANEL=1]
	@test -n "$(ID)" || { echo "usage: make new ID=my_module [PANEL=1]"; exit 2; }
	uv run --extra dev mate-module new "$(ID)" $(if $(filter 1 yes true,$(PANEL)),--panel)

widget: ## Scaffold a TSX widget into a module: make widget ID=my_module NAME=my-widget
	@test -n "$(ID)" -a -n "$(NAME)" || { echo "usage: make widget ID=my_module NAME=my-widget"; exit 2; }
	uv run --extra dev mate-module widget "$(ID)" "$(NAME)"

modules: ## List every module: id, version, name, runtime, UI
	uv run --extra dev mate-module list

validate: ## Validate every module (manifest, HOW_TO_USE, layout.json)
	uv run --extra dev mate-module validate

up: checkenv ## docker compose up (production-style images); DEV=1 adds the dev overlay (--reload, next dev)
ifneq ($(filter 1 yes true,$(DEV)),)
	docker compose -f docker-compose.yml -f compose.dev.yml up --build
else
	docker compose up -d --build
endif

down: ## Stop the compose stack
	docker compose down

build: ## Build both Docker images
	docker compose build

# --- Cluster images (docs/k8s/ha/06-images-ci.md). The api image is ~8 GB: every module
# venv, the JRE and the panel bundles are baked in. ------------------------------------
IMAGE_TAG ?= local

image-api: ## Build the k8s api image (apps/api/Dockerfile, target runtime) as mate/api:$(IMAGE_TAG)
	docker build -f apps/api/Dockerfile --build-arg GIT_SHA=$$(git rev-parse HEAD) -t mate/api:$(IMAGE_TAG) .

image-web: ## Build the web image (apps/web/Dockerfile, target runner) as mate/web:$(IMAGE_TAG)
	docker build -f apps/web/Dockerfile --build-arg GIT_SHA=$$(git rev-parse HEAD) -t mate/web:$(IMAGE_TAG) .

image-smoke: ## Run an image read-only as the cluster does: make image-smoke KIND=api [IMAGE=mate/api:local]
	python3 scripts/ci/image_smoke.py --kind $(KIND) --image $(or $(IMAGE),mate/$(KIND):$(IMAGE_TAG))

test: ## Run the Python test suite; make test ID=my_module runs one module's tests
ifneq ($(ID),)
	uv run --extra dev mate-module test "$(ID)"
else
	uv run --extra dev pytest apps/api/tests -v
endif

jvm: ## Build the JVM module SDK + example + conformance jars (needs JDK 17+)
	cd packages/module-sdk-jvm && ./gradlew build shadowJar :examples:performance-metrics:copyExampleJar

# --- CI lanes (docs/ci/README.md). GitHub Actions runs exactly these targets. ---------
BASE ?= origin/main
MODULES_TO_TEST ?= $(notdir $(patsubst %/tests,%,$(wildcard modules/*/tests)))

check-changed: ## Run only the CI lanes this branch's diff selects (vs $(BASE)); run before pushing
	@python3 scripts/ci/run_lanes.py --base $(BASE)

ci: ## Run every CI lane locally (the full suite; the pg lane needs docker or MATE_TEST_PG_URL)
	@python3 scripts/ci/run_lanes.py --full

ci-plan: ## Show which CI lanes the diff vs $(BASE) selects, and why
	@python3 scripts/ci/run_lanes.py --base $(BASE) --dry-run

ci-static: ## Lane: ruff, format, module manifests + guides, pyright ratchet, planner tests, deploy manifests
	uv run ruff check .
	uv run ruff format --check .
	uv run --extra dev mate-module validate
	uv run python -m mate.sdk.guide modules
	uv run --extra dev pytest scripts/ci/test_plan.py -q -p no:cacheprovider
	uv run --extra dev python scripts/ci/pyright_ratchet.py
	$(MAKE) deploy-validate

# Kubernetes manifests (deploy/, docs/k8s/ha/07-k8s.md K1). Needs kustomize (or kubectl),
# kubeconform and conftest on PATH: `make deploy-tools` installs the pinned CI versions.
deploy-tools: ## Install the pinned kustomize, kubeconform, conftest into .venv/bin (sha256-verified)
	bash scripts/ci/deploy_tools.sh .venv/bin

deploy-validate: ## Render deploy/ overlays, kubeconform -strict (vendored schemas), conftest, manifest tests
	uv run --extra dev pytest deploy/tests -q -p no:cacheprovider

deploy-dryrun: ## Server-side dry-run of both overlays on a local kind cluster (KIND_CLUSTER, default mate-k1)
	bash deploy/tests/kind-dryrun.sh $(KIND_CLUSTER)

API_TESTS ?= apps/api/tests
ci-api: ## Lane: API test suite, parallel (-n auto); API_TESTS="file ..." narrows it
	uv run --extra dev pytest $(API_TESTS) -q -p no:cacheprovider -n auto --durations=10

# Postgres 16 from scripts/ci/pg_up.sh (docker, or the server in MATE_TEST_PG_URL). Runs the
# `pg` tests and the `pg_parity` files on Postgres; the session DB is cloned from a template
# built with `alembic upgrade head`, so this also runs the migration chain as prod does.
PG_TESTS ?= apps/api/tests
ci-pg: ## Lane: Postgres 16 - migration chain, pg + pg_parity tests (needs docker or MATE_TEST_PG_URL)
	@url=$$(bash scripts/ci/pg_up.sh) && \
	MATE_TEST_DB=pg MATE_TEST_PG_URL="$${MATE_TEST_PG_URL:-$$url}" \
	uv run --extra dev pytest $(PG_TESTS) -q -p no:cacheprovider -n auto -m "pg or pg_parity" --durations=10

ci-modules: ## Lane: module test suites (MODULES_TO_TEST="a b", default all)
	@fail=0; for m in $(MODULES_TO_TEST); do \
	  echo "--- module $$m"; \
	  uv run --extra dev mate-module test $$m -q; rc=$$?; \
	  if [ $$rc -eq 5 ]; then echo "::warning title=$$m::no module tests ran (all skipped: module-only deps missing from the platform env)"; \
	  elif [ $$rc -ne 0 ]; then echo "::error title=$$m::module tests failed (rc=$$rc)"; fail=1; fi; \
	done; exit $$fail

ci-web: ## Lane: web typecheck + unit tests (vitest) + module panel bundles
	cd apps/web && pnpm typecheck
	cd apps/web && pnpm test
	cd apps/web && node scripts/bundle-modules.mjs

# JDK17_HOME=/path/to/jdk17 also runs the SDK's own tests on the oldest JDK the README
# promises (the SDK targets --release 17; CI sets it, locally it is optional).
JDK17_HOME ?=
ci-jvm: ## Lane: JVM SDK build + cross-runtime conformance (JDK 21); SDK tests on JDK17_HOME too
	$(MAKE) jvm
	uv run --extra dev pytest apps/api/tests/test_worker_conformance.py -q -p no:cacheprovider
	@if [ -n "$(JDK17_HOME)" ]; then \
	  echo "--- SDK tests on JDK 17 ($(JDK17_HOME))"; \
	  cd packages/module-sdk-jvm && JAVA_HOME="$(JDK17_HOME)" ./gradlew :sdk:test --rerun --no-daemon; \
	fi

typecheck: ## Type-check the web app
	cd apps/web && pnpm typecheck

fmt: ## Format Python with ruff
	uv run ruff check --fix .
	uv run ruff format .

codegen: ## Regenerate TS types from the running API's /openapi.json
	cd apps/web && pnpm codegen

docs: ## Rebuild the landing page's documentation site from landing/docs/content/*.md
	node landing/docs/build.mjs

deploy: ## Push + redeploy to the uni VM (run on the FB4-DEV-VPN)
	./scripts/deploy.sh

clean: ## Wipe local data + Keycloak Postgres volume – irrevocable
	rm -rf data/event_logs/* data/module_results/* data/users data/metadata.db data/metadata.db-wal data/metadata.db-shm data/.multi_user_migrated
	-docker volume rm flows-and-funds_kc-data 2>/dev/null || true
	@echo "data/ wiped and Keycloak volume removed. Module folders under modules/ are kept."
