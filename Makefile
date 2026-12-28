.DEFAULT_GOAL := help
.PHONY: ci check-changed ci-plan ci-static ci-api ci-postgres ci-modules ci-web ci-jvm ci-ops ci-ops-docker ci-images help install checkenv preflight dev api web lite reset e2e new widget modules validate up down build test jvm typecheck fmt clean codegen docs deploy catalog sandbox-check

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
	(uv run uvicorn mate.api.main:app --reload --reload-dir apps/api/src --reload-dir packages/module-sdk-py/src --app-dir apps/api/src --host 127.0.0.1 --port $(PORT) --timeout-graceful-shutdown 3) & \
	(cd apps/web && pnpm dev) & \
	if [ -n "$$MATE_PROM_JAVA8" ]; then (JAVA8="$$MATE_PROM_JAVA8" modules/prom_bridge/server/run-local.sh) & fi; \
	wait

api: preflight ## Run only the API (with --reload)
	uv run alembic -c apps/api/alembic.ini upgrade head
	uv run uvicorn mate.api.main:app --reload --reload-dir apps/api/src --reload-dir packages/module-sdk-py/src --app-dir apps/api/src --host 127.0.0.1 --port $(PORT) --timeout-graceful-shutdown 3

web: preflight ## Run only the web dev server
	set -a; . ./.env; set +a; cd apps/web && pnpm dev

lite: ## Low-memory native stack, no .env needed: make lite [MODULES=a,b] [PORT=] [WEB_PORT=]
	@MODULES="$(MODULES)" PORT="$(PORT)" WEB_PORT="$(WEB_PORT)" bash ./scripts/lite.sh

reset: ## Wipe the lite stack's data (data/lite only)
	rm -rf data/lite

e2e: ## Playwright checks: sign-in to shared dashboard, and the Studio (own ports and data)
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

# What the api image says it was built from (apps/api/src/mate/api/build.py).
COMMIT = MATE_COMMIT="$$(git describe --always --dirty --abbrev=40 --exclude='*' 2>/dev/null)"
up: checkenv ## docker compose up (production-style images); DEV=1 adds the dev overlay (--reload, next dev)
ifneq ($(filter 1 yes true,$(DEV)),)
	$(COMMIT) docker compose -f docker-compose.yml -f compose.dev.yml up --build
else
	$(COMMIT) docker compose up -d --build
endif

down: ## Stop the compose stack
	docker compose down

build: ## Build both Docker images
	docker compose build

test: ## Run the Python test suite; make test ID=my_module runs one module's tests
ifneq ($(ID),)
	uv run --extra dev mate-module test "$(ID)"
else
	uv run --extra dev pytest apps/api/tests -q -n auto
endif

jvm: ## Build the JVM module SDK + example + conformance jars (needs JDK 17+)
	cd packages/module-sdk-jvm && ./gradlew build shadowJar :examples:performance-metrics:copyExampleJar

# --- CI lanes (docs/ci/README.md). GitHub Actions runs exactly these targets. ---------
BASE ?= origin/main
MODULES_TO_TEST ?= $(notdir $(patsubst %/tests,%,$(wildcard modules/*/tests)))

# VERBOSE=1 prints what the lanes print; JSON=1 prints the plan as JSON with every reason.
LANE_FLAGS = $(if $(VERBOSE),--verbose)

check-changed: ## Run only the CI lanes this branch's diff selects (vs $(BASE)); run before pushing
	@python3 scripts/ci/run_lanes.py --base $(BASE) $(LANE_FLAGS)

ci: ## Run every CI lane locally (the full suite)
	@python3 scripts/ci/run_lanes.py --full $(LANE_FLAGS)

ci-plan: ## Show which CI lanes the diff vs $(BASE) selects, and why (JSON=1 for all of it)
	@python3 scripts/ci/run_lanes.py --base $(BASE) --dry-run $(if $(JSON),--json)

# AUDIT=--always audits the dependencies even if uv.lock is unchanged (the weekly run).
AUDIT ?=
ci-static: ## Lane: ruff, format, module manifests + guides + versions + scan, dependency audit, pyright ratchet, CI tests, SDK wheel proof
	uv run ruff check .
	uv run ruff format --check .
	uv run --extra dev mate-module validate
	uv run python -m mate.sdk.guide modules
	uv run --extra dev python scripts/ci/module_checks.py --base $(BASE)
	uv run --extra dev pytest scripts/ci/test_plan.py scripts/ci/test_module_checks.py scripts/ci/test_audit_deps.py scripts/ci/test_web_audit.py -q -p no:cacheprovider
	uv run --extra dev python scripts/ci/audit_deps.py --base $(BASE) $(AUDIT)
	uv run --extra dev python scripts/ci/pyright_ratchet.py
	python3 scripts/ci/sdk_wheel_proof.py

API_TESTS ?= apps/api/tests
ci-api: ## Lane: API test suite, parallel (-n auto); API_TESTS="file ..." narrows it
	uv run --extra dev pytest $(API_TESTS) -q -p no:cacheprovider -n auto --durations=10

# Durability and JIT off and no passwords: with a new connection per test they cost more
# than the queries. The database lives in memory and ends with the container.
ci-postgres: ## The API suite on PostgreSQL 16, production's database (Docker; own container)
	@id=$$(docker run -d --rm --tmpfs /var/lib/postgresql/data -p 127.0.0.1::5432 \
	  -e POSTGRES_USER=mate -e POSTGRES_HOST_AUTH_METHOD=trust postgres:16-alpine \
	  -c fsync=off -c synchronous_commit=off -c full_page_writes=off -c jit=off \
	  -c max_connections=400) || exit 1; \
	trap "docker stop -t 1 $$id >/dev/null" EXIT; trap "exit 130" INT TERM; \
	until docker exec $$id pg_isready -q -U mate -h 127.0.0.1; do \
	  docker inspect $$id >/dev/null || exit 1; done; \
	TEST_POSTGRES_URL="postgresql://mate@$$(docker port $$id 5432)/postgres" $(MAKE) ci-api

ci-modules: ## Lane: module test suites (MODULES_TO_TEST="a b", default all)
	@fail=0; for m in $(MODULES_TO_TEST); do \
	  echo "--- module $$m"; \
	  uv run --extra dev mate-module test $$m -q; rc=$$?; \
	  if [ $$rc -eq 5 ]; then echo "::warning title=$$m::no module tests ran (all skipped: module-only deps missing from the platform env)"; \
	  elif [ $$rc -ne 0 ]; then echo "::error title=$$m::module tests failed (rc=$$rc)"; fail=1; fi; \
	done; exit $$fail

ci-web: ## Lane: web dependency audit, lint, typecheck, module panel bundles + their CSS + usage vocabulary
	python3 scripts/ci/web_audit.py
	cd apps/web && pnpm lint
	cd apps/web && pnpm typecheck
	cd apps/web && node scripts/bundle-modules.mjs
	cd apps/web && node --test scripts/*.test.mjs
	cd apps/web && node scripts/check-module-css.mjs
	cd apps/web && node scripts/check-usage-vocabulary.mjs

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

ci-ops: ## Lane: compose files, deploy + backup scripts (needs the docker CLI, no daemon)
	uvx --from shellcheck-py==0.11.0.1 shellcheck -x -S warning -P SCRIPTDIR scripts/*.sh scripts/ci/*.sh scripts/lib/ops.sh infra/*.sh infra/keycloak/*.sh
	uv run --extra dev pytest scripts/ci/test_compose.py scripts/ci/test_deploy.py scripts/ci/test_monitor.py -q -p no:cacheprovider -n auto

ci-ops-docker: ## Lane ops, the part with containers: the proxy, and a backup restored on a clean stack (restic)
	uv run --extra dev pytest scripts/ci/test_caddy.py -q -p no:cacheprovider
	uv run --extra dev python scripts/ci/backup_drill.py

# The api image is also the module sandbox, so its test is the attack test.
IMAGES ?= api web keycloak
ci-images: ## Lane: build the images and start them as production does (IMAGES="api web keycloak"; Docker)
	@set -e; for image in $(IMAGES); do echo "--- image $$image"; case $$image in \
	  api) $(MAKE) sandbox-check ;; \
	  web) ./scripts/ci/check_web_image.sh ;; \
	  keycloak) docker build -f infra/keycloak/Dockerfile -t mate-ci-keycloak:latest . ;; \
	  *) echo "unknown image $$image"; exit 1 ;; \
	esac; done

typecheck: ## Type-check the web app
	cd apps/web && pnpm typecheck

fmt: ## Format Python with ruff
	uv run ruff check --fix .
	uv run ruff format .

codegen: ## Regenerate TS types from the running API's /openapi.json
	cd apps/web && pnpm codegen

catalog: ## Regenerate modules/CATALOG.md and the landing page's module counts
	uv run mate-module list --markdown > modules/CATALOG.md.tmp && mv modules/CATALOG.md.tmp modules/CATALOG.md
	uv run python scripts/ci/module_checks.py --write-counts

sandbox-check: ## Try to break out of the module sandbox (Docker; run after changing it)
	uv run python scripts/sandbox_check.py

docs: ## Rebuild the landing page's documentation site from landing/docs/content/*.md
	node landing/docs/build.mjs

deploy: ## Deploy origin/main to the uni VM (on the FB4-DEV-VPN; try ./scripts/deploy.sh --dry-run first)
	./scripts/deploy.sh

clean: ## Wipe local data + the Docker stack's databases (app, Keycloak) – irrevocable
	-docker compose down --volumes --remove-orphans
	rm -rf data/datasets data/event_logs/* data/module_results/* data/users data/metadata.db data/metadata.db-wal data/metadata.db-shm data/.multi_user_migrated
	@echo "data/ and the Docker databases wiped. Module folders under modules/ are kept."
