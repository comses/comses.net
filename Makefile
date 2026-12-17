# A preview must not be combined with a mutating goal, including under make -j.
ifneq ($(filter deploy-preflight,$(MAKECMDGOALS)),)
ifneq ($(words $(MAKECMDGOALS)),1)
$(error deploy-preflight must be the sole goal)
endif
endif

DOCKER_SHARED_DIR=$(COMSES_SHARED_ROOT)
# Writable shared paths. Deployed hosts provision these before Compose starts;
# this target retains the convenient repository-local behavior for development.
# `data` directory is used for direct postgres db server-side outputs, e.g., postgres COPY commands issued in
# ./manage.py export_raw_data
DOCKER_SHARED_SUBDIRS=.latest backups data extract incoming library media redis repository static statistics tests tls/well-known uploads vite
DOCKER_LOG_SUBDIRS=nginx

BUILD_DIR=build
SECRETS_DIR=${COMSES_SECRETS_ROOT}
DB_PASSWORD_PATH=${SECRETS_DIR}/db_password
PGPASS_PATH=${SECRETS_DIR}/.pgpass
SECRET_KEY_PATH=${SECRETS_DIR}/django_secret_key
DOWNLOAD_ANALYTICS_HMAC_KEY_PATH=${SECRETS_DIR}/download_analytics_hmac_key
EXT_SECRETS=hcaptcha_secret github_client_secret orcid_client_secret discourse_api_key discourse_sso_secret librarian_sso_secret mail_api_key datacite_api_password youtube_api_key github_integration_app_private_key github_integration_app_webhook_secret cloudflare_ai_api_token voyager_ai_api_key
GENERATED_SECRETS=$(DB_PASSWORD_PATH) $(PGPASS_PATH) $(SECRET_KEY_PATH) $(DOWNLOAD_ANALYTICS_HMAC_KEY_PATH)

ENVREPLACE := deploy/scripts/envreplace
DEPLOY_CONF_DIR=deploy/conf
ENV_TEMPLATE=${DEPLOY_CONF_DIR}/.env.template
DOCKER_BUILD_FLAGS ?=

# assumes a .tar.xz file
BORG_REPO_URL := https://example.com/repo.tar.xz
BORG_REPO_PATH=${BUILD_DIR}/repo.tar.xz
REPO_BACKUPS_PATH=${DOCKER_SHARED_DIR}/backups

# DEPLOY_ENVIRONMENT must be set in config.mk
include config.mk
include .env

# Resolve the physical checkout once for every Compose invocation, including
# rendering and recursive builds. Leave Compose project-name selection intact.
DOCKER ?= docker
SLEEP ?= sleep
COMPOSE_ROOT := $(shell pwd -P)
DEPLOY_SCRIPTS_DIR ?= deploy/scripts
COMPOSE_SOURCE_ROOT ?= $(COMPOSE_ROOT)
COMPOSE_BASE := $(DOCKER) compose --project-directory "$(COMPOSE_ROOT)"
# Runtime commands must use the same file as the final deployment preflight.
COMPOSE := $(COMPOSE_BASE) -f docker-compose.yml
# Check each helper immediately: later shell calls overwrite .SHELLSTATUS.
COMPOSE_SOURCE_FILES := $(shell bash "$(DEPLOY_SCRIPTS_DIR)/storage-layout.sh" --compose-files "$(DEPLOY_ENVIRONMENT)")
ifneq ($(.SHELLSTATUS),0)
$(error cannot resolve Compose overlays from storage-layout.sh)
endif
ifeq ($(origin COMSES_APP_ROOT),undefined)
COMSES_APP_ROOT := $(shell bash "$(DEPLOY_SCRIPTS_DIR)/storage-layout.sh" --get APP_ROOT "$(DEPLOY_ENVIRONMENT)" "")
ifneq ($(.SHELLSTATUS),0)
$(error cannot resolve COMSES_APP_ROOT from storage-layout.sh)
endif
endif
ifeq ($(origin COMSES_SHARED_ROOT),undefined)
COMSES_SHARED_ROOT := $(shell bash "$(DEPLOY_SCRIPTS_DIR)/storage-layout.sh" --get SHARED_ROOT "$(DEPLOY_ENVIRONMENT)" "$(COMSES_APP_ROOT)")
ifneq ($(.SHELLSTATUS),0)
$(error cannot resolve COMSES_SHARED_ROOT from storage-layout.sh)
endif
endif
ifeq ($(origin COMSES_POSTGRES_ROOT),undefined)
COMSES_POSTGRES_ROOT := $(shell bash "$(DEPLOY_SCRIPTS_DIR)/storage-layout.sh" --get POSTGRES_ROOT "$(DEPLOY_ENVIRONMENT)" "$(COMSES_APP_ROOT)")
ifneq ($(.SHELLSTATUS),0)
$(error cannot resolve COMSES_POSTGRES_ROOT from storage-layout.sh)
endif
endif
ifeq ($(origin COMSES_LOG_ROOT),undefined)
COMSES_LOG_ROOT := $(shell bash "$(DEPLOY_SCRIPTS_DIR)/storage-layout.sh" --get LOG_ROOT "$(DEPLOY_ENVIRONMENT)" "$(COMSES_APP_ROOT)")
ifneq ($(.SHELLSTATUS),0)
$(error cannot resolve COMSES_LOG_ROOT from storage-layout.sh)
endif
endif
ifeq ($(origin COMSES_BACKUPS_ROOT),undefined)
COMSES_BACKUPS_ROOT := $(shell bash "$(DEPLOY_SCRIPTS_DIR)/storage-layout.sh" --get BACKUPS_ROOT "$(DEPLOY_ENVIRONMENT)" "$(COMSES_APP_ROOT)")
ifneq ($(.SHELLSTATUS),0)
$(error cannot resolve COMSES_BACKUPS_ROOT from storage-layout.sh)
endif
endif
ifeq ($(origin COMSES_SECRETS_ROOT),undefined)
COMSES_SECRETS_ROOT := $(shell bash "$(DEPLOY_SCRIPTS_DIR)/storage-layout.sh" --get SECRETS_ROOT "$(DEPLOY_ENVIRONMENT)" "$(COMSES_APP_ROOT)")
ifneq ($(.SHELLSTATUS),0)
$(error cannot resolve COMSES_SECRETS_ROOT from storage-layout.sh)
endif
endif

# Deployed hosts are provisioned explicitly; local and CI Compose bind mounts
# must exist because create_host_path is intentionally disabled.
COMPOSE_STORAGE_PREREQUISITES :=
ifeq ($(filter staging prod,$(DEPLOY_ENVIRONMENT)),)
COMPOSE_STORAGE_PREREQUISITES := $(DOCKER_SHARED_DIR) $(COMSES_POSTGRES_ROOT)
endif

PATH := $(HOME)/.local/bin:$(PATH)
# export all variables
# https://unix.stackexchange.com/questions/235223/makefile-include-env-file
# https://www.gnu.org/software/make/manual/html_node/Variables_002fRecursion.html
.EXPORT_ALL_VARIABLES:
# release-version rewrites .env after Make has parsed it. Let Compose read the
# updated file instead of exporting Make's stale RELEASE_VERSION value.
unexport RELEASE_VERSION

.PHONY: build
build: docker-compose.yml secrets $(COMPOSE_STORAGE_PREREQUISITES)
	@$(COMPOSE) build --pull --parallel $(DOCKER_BUILD_FLAGS)

$(BORG_REPO_PATH):
	@mkdir -p $(@D)
	wget -c ${BORG_REPO_URL} -O $@

ifeq ($(filter deploy-preflight,$(MAKECMDGOALS)),)
config.mk:
	@envsubst < ${DEPLOY_CONF_DIR}/config.mk.template > config.mk
endif

.PHONY: $(DOCKER_SHARED_DIR)
$(DOCKER_SHARED_DIR):
	@for d in ${DOCKER_SHARED_SUBDIRS} ; do \
		mkdir -p ${DOCKER_SHARED_DIR}/$$d ; \
	done
	@# Elasticsearch writes as UID 1000. Once prepared, this subtree may not be traversable by the host user.
	@if [ ! -e ${DOCKER_SHARED_DIR}/elasticsearch ]; then \
		mkdir -p ${DOCKER_SHARED_DIR}/elasticsearch/v9/primary ${DOCKER_SHARED_DIR}/elasticsearch/v9/secondary ; \
		chmod 0777 ${DOCKER_SHARED_DIR}/elasticsearch ${DOCKER_SHARED_DIR}/elasticsearch/v9 ${DOCKER_SHARED_DIR}/elasticsearch/v9/primary ${DOCKER_SHARED_DIR}/elasticsearch/v9/secondary ; \
	elif [ -w ${DOCKER_SHARED_DIR}/elasticsearch ]; then \
		mkdir -p ${DOCKER_SHARED_DIR}/elasticsearch/v9/primary ${DOCKER_SHARED_DIR}/elasticsearch/v9/secondary ; \
		chmod 0777 ${DOCKER_SHARED_DIR}/elasticsearch ${DOCKER_SHARED_DIR}/elasticsearch/v9 ${DOCKER_SHARED_DIR}/elasticsearch/v9/primary ${DOCKER_SHARED_DIR}/elasticsearch/v9/secondary ; \
	fi
	@for d in ${DOCKER_LOG_SUBDIRS} ; do \
		mkdir -p ${COMSES_LOG_ROOT}/$$d ; \
	done

$(COMSES_POSTGRES_ROOT):
	@mkdir -p $@

${SECRETS_DIR}:
	@mkdir -p ${SECRETS_DIR}

$(SECRET_KEY_PATH): | ${SECRETS_DIR}
	@SECRET_KEY=$$(openssl rand -base64 48); \
	echo "$${SECRET_KEY}" > $(SECRET_KEY_PATH); \
	chmod 0600 $(SECRET_KEY_PATH)

$(DOWNLOAD_ANALYTICS_HMAC_KEY_PATH): | ${SECRETS_DIR}
	@umask 077; tmp=$$(mktemp "${SECRETS_DIR}/.download_analytics_hmac_key.XXXXXX"); \
	trap 'rm -f "$$tmp"' EXIT; \
	openssl rand -hex 32 > "$$tmp" && mv "$$tmp" "$@"

$(DB_PASSWORD_PATH): | ${SECRETS_DIR}
	@DB_PASSWORD=$$(openssl rand -base64 48); \
	TODAY=$$(date +%Y-%m-%d-%H:%M:%S); \
	if [ -f $(DB_PASSWORD_PATH) ]; \
	then \
	  cp "$(DB_PASSWORD_PATH)" "$(DB_PASSWORD_PATH)_$$TODAY"; \
	fi; \
	echo "$${DB_PASSWORD}" > $(DB_PASSWORD_PATH); \
	chmod 0600 $(DB_PASSWORD_PATH)
	@echo "db password at $(DB_PASSWORD_PATH) was reset, may need to manually update existing db password"

$(PGPASS_PATH): $(DB_PASSWORD_PATH) | ${SECRETS_DIR}
	@echo "${DB_HOST}:5432:*:${DB_USER}:$$(cat $(DB_PASSWORD_PATH))" > $(PGPASS_PATH)
	@chmod 0600 $(PGPASS_PATH)

.PHONY: release-version
release-version: .env
	@$(ENVREPLACE) RELEASE_VERSION $$(git describe --tags --abbrev=1 2>/dev/null || git rev-parse --short HEAD) .env
	@chmod 0600 .env

ifeq ($(filter deploy-preflight,$(MAKECMDGOALS)),)
.env: $(DB_PASSWORD_PATH) $(SECRET_KEY_PATH)
	@if [ ! -f .env ]; then \
		cp $(ENV_TEMPLATE) .env; \
	fi; \
	# $(ENVREPLACE) DB_PASSWORD $$(cat $(DB_PASSWORD_PATH)) .env; \
	# $(ENVREPLACE) SECRET_KEY $$(cat $(SECRET_KEY_PATH)) .env; \
	$(ENVREPLACE) TEST_BASIC_AUTH_PASSWORD $$(openssl rand -base64 42) .env; \
	chmod 0600 .env

endif

.PHONY: docker-compose.yml
docker-compose.yml: base.yml dev.yml staging.yml test.yml prod.yml config.mk \
	$(PGPASS_PATH) $(DOWNLOAD_ANALYTICS_HMAC_KEY_PATH) release-version .env $(COMPOSE_STORAGE_PREREQUISITES)
	@case "$(DEPLOY_ENVIRONMENT)" in dev|staging|test|prod) ;; *) echo "invalid deployment environment" >&2; exit 1;; esac
	@set -eu; umask 077; tmp=$$(mktemp ./docker-compose.yml.XXXXXX); \
	trap 'rm -f "$$tmp"' EXIT HUP INT TERM; \
	$(COMPOSE_BASE) $(addprefix -f ,$(COMPOSE_SOURCE_FILES)) config > "$$tmp"; \
	mv -f "$$tmp" docker-compose.yml

.PHONY: set-db-password
set-db-password: $(DB_PASSWORD_PATH) .env
	$(COMPOSE) exec db psql comsesnet comsesnet -c "ALTER USER ${DB_USER} with password '$(shell cat ${DB_PASSWORD_PATH})';"

.PHONY: secrets
secrets: $(SECRETS_DIR) $(GENERATED_SECRETS)
	@for secret_path in $(EXT_SECRETS); do \
		touch ${SECRETS_DIR}/$$secret_path; \
		chmod 0600 ${SECRETS_DIR}/$$secret_path; \
	done

.PHONY: deploy
deploy:
	@"$(DEPLOY_SCRIPTS_DIR)/deploy-preflight"
	+@$(MAKE) build
	$(COMPOSE) pull -q db redis elasticsearch
ifneq ($(DEPLOY_ENVIRONMENT),dev)
	$(COMPOSE) pull -q nginx
endif
	@"$(DEPLOY_SCRIPTS_DIR)/deploy-preflight" --rendered docker-compose.yml
	$(COMPOSE) up -d --quiet-pull
	$(SLEEP) 42
	$(COMPOSE) exec server inv prepare

# Application preparation is shared by normal deployment and seed recovery.
.PHONY: prepare
prepare:
	$(COMPOSE) run --rm --no-deps --interactive=false --no-tty --entrypoint inv server prepare

.PHONY: stop
stop:
	@test -f docker-compose.yml || { echo "docker-compose.yml is required; refusing to regenerate configuration during shutdown" >&2; exit 1; }
ifneq ($(filter staging prod,$(DEPLOY_ENVIRONMENT)),)
	$(COMPOSE) stop --timeout 120 nginx
endif
	@set -eu; \
	services=$$($(COMPOSE) config --services); \
	for service in scheduler worker; do \
		if printf '%s\n' "$$services" | grep -Fxq "$$service"; then \
			$(COMPOSE) stop --timeout 180 "$$service"; \
		fi; \
	done
	$(COMPOSE) stop --timeout 180 server
	@set -eu; \
	if $(COMPOSE) ps --status running --services | grep -Fxq redis; then \
		redis_save=$$($(COMPOSE) exec -T redis redis-cli -s /data/redis.sock SAVE) || { \
			echo "Redis SAVE failed; refusing to stop stateful services" >&2; \
			exit 1; \
		}; \
		if [ "$$redis_save" != OK ]; then \
			echo "Redis SAVE returned an unexpected response; refusing to stop stateful services" >&2; \
			exit 1; \
		fi; \
	fi
	$(COMPOSE) stop --timeout 120
	@set -eu; \
	remaining_services=$$($(COMPOSE) ps --status running --services); \
	if [ -n "$$remaining_services" ]; then \
		echo "Services still running after graceful stop:" >&2; \
		printf '%s\n' "$$remaining_services" >&2; \
		exit 1; \
	fi; \
	force_killed_services=; \
	for container_id in $$($(COMPOSE) ps --all --quiet); do \
		container_state=$$($(DOCKER) inspect --format '{{.Name}} {{.State.ExitCode}}' "$$container_id"); \
		container_name=$${container_state% *}; \
		exit_code=$${container_state##* }; \
		if [ "$$exit_code" -eq 137 ]; then \
			force_killed_services="$$force_killed_services $${container_name#/}"; \
		fi; \
	done; \
	if [ -n "$$force_killed_services" ]; then \
		echo "Containers required SIGKILL after their graceful-stop timeout:$$force_killed_services" >&2; \
		exit 1; \
	fi
	@echo "CoMSES services stopped; shut down the host separately after any infrastructure maintenance checks."

.PHONY: prepare-host-storage
prepare-host-storage:
	deploy/scripts/prepare-host-storage

.PHONY: deploy-preflight
deploy-preflight:
	@"$(DEPLOY_SCRIPTS_DIR)/deploy-preflight" --source-root "$(COMPOSE_SOURCE_ROOT)"

.PHONY: storage-preflight
storage-preflight:
	@deploy/scripts/storage-preflight

.PHONY: test-storage-scripts
test-storage-scripts:
	deploy/scripts/tests/run-tests.sh

.PHONY: test-deploy-contracts
test-deploy-contracts:
	python3 -m unittest deploy.tests.test_makefile deploy.tests.test_compose_ownership deploy.tests.test_deploy_preflight

.PHONY: test-seed-provisioning
test-seed-provisioning:
	python3 -m unittest deploy.tests.test_seed_provisioning

.PHONY: verify-compose-storage
verify-compose-storage: docker-compose.yml
	@deploy/scripts/verify-compose-storage

.PHONY: verify-container-storage
verify-container-storage: verify-compose-storage
	@set -eu; \
	services=$$($(COMPOSE) config --services); \
	for service in $$services; do \
		case "$$service" in server|worker|scheduler) ;; *) continue ;; esac; \
		$(COMPOSE) run --rm --no-deps --entrypoint sh $$service -c 'grep -F " /shared " /proc/mounts && grep -F " /shared/logs " /proc/mounts && test -d /shared/backups && test ! -e /shared/postgres'; \
	done
	$(COMPOSE) run --rm --no-deps --entrypoint sh db -c 'grep -F " /var/lib/postgresql/data " /proc/mounts'
ifneq ($(filter staging prod,$(DEPLOY_ENVIRONMENT)),)
	$(COMPOSE) run --rm --no-deps --entrypoint sh nginx -c 'grep -F " /var/log/nginx " /proc/mounts && grep -F " /srv/media " /proc/mounts'
endif

$(REPO_BACKUPS_PATH):
	@echo "$(REPO_BACKUPS_PATH) did not exist, creating now"
	mkdir -p $(REPO_BACKUPS_PATH)

.PHONY: restore
restore: build $(BORG_REPO_PATH) | $(REPO_BACKUPS_PATH)
	@set -eu; \
	clean=$$($(COMPOSE) config --format json | python3 -c 'import json, sys; print(json.load(sys.stdin)["services"]["server"]["environment"].get("CLEAN_DATABASE", ""))'); \
	if [ "$$clean" = true ]; then \
		echo "Set CLEAN_DATABASE=false before restoring to preserve the restored database." >&2; exit 1; \
	fi; \
	active=$$($(COMPOSE) ps --services --status running --status paused --status restarting); \
	for service in $$active; do \
		case "$$service" in server|worker|scheduler) \
			echo "Stop $$service before restoring the database and shared files." >&2; exit 1 ;; \
		esac; \
	done
	@stamp=$$(date -u +%Y%m%dT%H%M%SZ); \
	if [ -e $(REPO_BACKUPS_PATH)/repo ]; then \
		preserved=$(REPO_BACKUPS_PATH)/repo.pre-restore.$$stamp; \
		echo "Preserving existing Borg repository at $$preserved"; \
		sudo mv $(REPO_BACKUPS_PATH)/repo $$preserved; \
	fi
	sudo tar -Jxf $(BORG_REPO_PATH) -C $(REPO_BACKUPS_PATH)
	$(COMPOSE) up -d --wait --wait-timeout 120 --quiet-pull db
	$(COMPOSE) run --rm --no-deps server inv borg.restore
	$(COMPOSE) up -d --quiet-pull

.PHONY: clean
clean:
	@stamp=$$(date -u +%Y%m%dT%H%M%SZ); \
	destination=$(COMSES_SECRETS_ROOT)/generated-config-$$stamp; \
	install -d -m 0700 $$destination; \
	echo "Preserving generated configuration at $$destination"; \
	mv .env config.mk docker-compose.yml $$destination/

.PHONY: clean_deploy
clean_deploy: clean
	+@$(MAKE) deploy

.PHONY: test test-prebuilt
test: build
	$(COMPOSE) run --quiet-pull --rm server /code/deploy/test.sh $(TEST_ARGS)

test-prebuilt: docker-compose.yml secrets $(COMPOSE_STORAGE_PREREQUISITES)
	@config=$$($(COMPOSE) config --format json) && \
	printf '%s\n' "$$config" | python3 "$(DEPLOY_SCRIPTS_DIR)/check-prebuilt-images" $(DOCKER)
	$(COMPOSE) run --quiet-pull --rm server /code/deploy/test.sh $(TEST_ARGS)

# e2e testing setup

E2E_SHARED_DIR=${DOCKER_SHARED_DIR}/e2e
E2E_BACKUPS_PATH=${E2E_SHARED_DIR}/backups
E2E_REPO_PATH=${E2E_BACKUPS_PATH}/repo

$(E2E_REPO_PATH):
	mkdir -p $(E2E_BACKUPS_PATH)
	wget -c --no-check-certificate ${BORG_REPO_URL} -P $(E2E_BACKUPS_PATH)
	tar -Jxf $(E2E_BACKUPS_PATH)/repo.tar.xz -C $(E2E_BACKUPS_PATH)

.PHONY: e2e e2e-build e2e-prebuilt
e2e: e2e-build
e2e-build e2e-prebuilt: docker-compose.yml secrets $(DOCKER_SHARED_DIR) $(E2E_REPO_PATH)
e2e-build:
	$(COMPOSE_BASE) -f docker-compose.yml -f e2e.yml build -q
e2e e2e-prebuilt:
	$(COMPOSE_BASE) -f docker-compose.yml -f e2e.yml up --no-build -d --quiet-pull
	$(SLEEP) 42
	$(COMPOSE_BASE) -f docker-compose.yml -f e2e.yml exec server bash -c "\
		inv borg.restore --force && \
		inv prepare"

E2E_NPM_COMPOSE_RUN = $(COMPOSE_BASE) -f docker-compose.yml -f e2e.yml run --rm --no-deps -v "$(CURDIR)/e2e:/e2e" -w /e2e vite

.PHONY: e2e-deps-install-lock
e2e-deps-install-lock: docker-compose.yml
	$(E2E_NPM_COMPOSE_RUN) npm install --package-lock-only --no-audit --no-fund --cache /tmp/npm-global
	$(E2E_NPM_COMPOSE_RUN) npm ci --no-audit --no-fund --cache /tmp/npm-global

.PHONY: e2e-deps-update-lock
e2e-deps-update-lock: docker-compose.yml
	$(E2E_NPM_COMPOSE_RUN) npm update --package-lock-only --no-audit --no-fund --cache /tmp/npm-global
	$(E2E_NPM_COMPOSE_RUN) npm ci --no-audit --no-fund --cache /tmp/npm-global

.PHONY: e2e-deps
e2e-deps: e2e-deps-update-lock

.PHONY: gen-secret
gen-secret:
	@python3 -c 'import secrets; print(secrets.token_urlsafe(32))'

.PHONY: check fix format
check:
	uv run ruff check .
	uv run ruff format . --check

fix:
	uv run ruff check . --fix
	uv run ruff format .

format:
	uv run ruff format .
