# Profile-scoped lifecycle commands for the generated single-node team stack.
# Runtime settings come from .env.<profile>; generated Compose files are disposable.
SHELL := /bin/bash

PROFILE ?=
# Restrict every lifecycle command to one explicitly named single-node profile.
ifneq (,$(PROFILE))
ifneq (1,$(words $(PROFILE)))
$(error PROFILE="$(PROFILE)" must be a single word)
endif
ifeq (,$(filter pbench-single-node-%,$(PROFILE)))
$(error PROFILE=$(PROFILE) is not a single-node profile; use PROFILE=pbench-single-node-<task>)
endif
endif
ENV_DIR ?= .
ENV_FILE := $(ENV_DIR)/.env.$(PROFILE)
PROJECT  := omcgitea-$(PROFILE)

ENV_DATA_ROOT := $(shell grep -E '^DATA_ROOT=' $(ENV_FILE) 2>/dev/null | tail -n1 | cut -d= -f2-)
DATA_DIR := $(if $(ENV_DATA_ROOT),$(ENV_DATA_ROOT),.claude-team-data)/$(PROFILE)
ifneq (1,$(words $(DATA_DIR)))
$(error DATA_DIR "$(DATA_DIR)" must be a single path; check DATA_ROOT in $(ENV_FILE))
endif

SUDO ?= sudo -E

PBENCH_COMPOSE_DIR ?= docker
COMPOSE_BASE := $(PBENCH_COMPOSE_DIR)/_gen-prod.$(PROFILE).yml
COMPOSE_OVERLAY ?= -f docker/docker-compose.pbench.yml
PBENCH_FROZEN_COMPOSE ?= $(if $(wildcard $(PBENCH_COMPOSE_DIR)/$(PROFILE).sha256),1,0)
ifeq ($(PBENCH_FROZEN_COMPOSE),1)
override COMPOSE_OVERLAY := -f "$(PBENCH_COMPOSE_DIR)/pbench-overlay.yml" -f "$(PBENCH_COMPOSE_DIR)/machine-overlay.yml"
else
# For the low-level interface only: refresh after an input is edited.
RENDER_INPUTS := $(ENV_FILE) tools/gen-compose-prod.py tools/team_config.py tools/worker_runtimes.py tools/llm/providers.py \
                 $(shell sed -n 's/^AGENT_TEAM_SNAPSHOT=//p' "$(ENV_FILE)" 2>/dev/null)
endif

# Unset these legacy model/identity keys; the launcher scrubs other profile conflicts.
COMPOSE ?= env -u ANTHROPIC_BASE_URL -u ANTHROPIC_MODEL -u ANTHROPIC_API_KEY \
            -u AGENT_KIND -u COPILOT_PROVIDER_TYPE \
            -u GITEA_HOST -u GITEA_TOKEN \
            $(SUDO) docker compose -f $(COMPOSE_BASE) $(COMPOSE_OVERLAY) \
            --project-directory $(CURDIR)/docker \
            --project-name $(PROJECT) --env-file $(ENV_FILE) \
            --profile $(PROFILE)

.PHONY: help up down logs ps build pull rebuild clean wipe \
        bootstrap-rerun reset-tokens check-env require-profile prep-mm-dirs render-pbench-base compose-services compose-ready

help:
	@printf '%s\t%s\n' \
	    check-env 'Verify .env.<profile> has the required keys' \
	    up 'Start PROFILE using prebuilt local images only (no build or pull)' \
	    compose-services 'Print every service name for PROFILE (used to split infra from agents)' \
	    down 'Stop containers (keep data)' \
	    logs 'Tail logs' \
	    ps 'List service status' \
	    build '(Re)build images' \
	    pull 'Pull base images' \
	    rebuild 'Force rebuild + restart' \
	    clean 'Stop containers and wipe THIS profile'"'"'s data dir (DESTRUCTIVE)' \
	    wipe 'Alias for clean' \
	    bootstrap-rerun 'Re-run bootstrap (idempotent)' \
	    reset-tokens 'Wipe tokens but keep gitea data (forces token rotation)'

require-profile:
	@test -n "$(PROFILE)" || (echo "ERROR: PROFILE is required, e.g. make up PROFILE=pbench-single-node-pandoc" >&2 && exit 1)

check-env: require-profile
	@test -f $(ENV_FILE) || (echo "ERROR: $(ENV_FILE) missing — generate it with scripts/pbench_gen_env.sh" && exit 1)
	@grep -q '^GITEA_ADMIN_PASSWORD=.\+' $(ENV_FILE) || (echo "ERROR: GITEA_ADMIN_PASSWORD not set in $(ENV_FILE)" && exit 1)

render-pbench-base: $(COMPOSE_BASE)

$(COMPOSE_BASE): $(RENDER_INPUTS) | require-profile
	@mkdir -p "$(PBENCH_COMPOSE_DIR)"
	@set -eu; umask 077; tmp=$$(mktemp "$(COMPOSE_BASE).XXXXXX"); trap 'rm -f -- "$$tmp"' EXIT; \
	PBENCH_WORKERS_PER_TEAM="$$(grep -E '^PBENCH_WORKERS_PER_TEAM=' $(ENV_FILE) 2>/dev/null | cut -d= -f2)" \
	PBENCH_AGENT_BASE_URL="$$(grep -E '^PBENCH_AGENT_BASE_URL=' $(ENV_FILE) 2>/dev/null | cut -d= -f2-)" \
	AGENT_TEAM_SNAPSHOT="$$(grep -E '^AGENT_TEAM_SNAPSHOT=' $(ENV_FILE) 2>/dev/null | cut -d= -f2-)" \
	python3 tools/gen-compose-prod.py > "$$tmp"; mv -- "$$tmp" "$(COMPOSE_BASE)"

ifeq ($(PBENCH_FROZEN_COMPOSE),1)
compose-ready: require-profile
	@cd "$(PBENCH_COMPOSE_DIR)" && sha256sum --check --status "$(PROFILE).sha256" || \
	    { echo "Missing or changed frozen Compose inputs for $(PROFILE); prepare a new launch" >&2; exit 1; }
else
compose-ready: render-pbench-base
endif

up: check-env compose-ready prep-mm-dirs
	$(COMPOSE) up -d --no-build --pull never $(UP_FLAGS) $(SERVICES)

SERVICES ?=

UP_FLAGS ?=

compose-services: compose-ready
ifeq ($(PBENCH_FROZEN_COMPOSE),1)
	@cat "$(PBENCH_COMPOSE_DIR)/$(PROFILE).services"
else
	@$(COMPOSE) config --services
endif

# Mattermost writes its host-mounted directories as container UID/GID 2000.
prep-mm-dirs: require-profile
	@$(SUDO) mkdir -p $(DATA_DIR)/mattermost/data $(DATA_DIR)/mattermost/logs $(DATA_DIR)/mattermost/config $(DATA_DIR)/mattermost/plugins
	@$(SUDO) chown -R 2000:2000 $(DATA_DIR)/mattermost

down: compose-ready
	$(COMPOSE) down

logs: compose-ready
	$(COMPOSE) logs -f --tail=200

ps: compose-ready
	$(COMPOSE) ps

build: compose-ready
	$(COMPOSE) build

pull: compose-ready
	$(COMPOSE) pull

rebuild:
	$(MAKE) down
	$(MAKE) build
	$(MAKE) up

# Explicitly destructive: stop the selected profile and delete its persistent data.
clean: down
	@test -n "$(PROFILE)"
	$(SUDO) rm -rf $(DATA_DIR)
	@echo "Cleaned $(DATA_DIR)/"

wipe: clean

bootstrap-rerun: compose-ready
	$(SUDO) rm -f $(DATA_DIR)/tokens/.bootstrap-done
	$(COMPOSE) up --no-build --pull never bootstrap

reset-tokens: require-profile
	$(SUDO) rm -rf $(DATA_DIR)/tokens
