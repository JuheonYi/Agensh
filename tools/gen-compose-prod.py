#!/usr/bin/env python3
# Emit the team Compose base to stdout, expanding one worker/router pair per agent.
# Make writes this to docker/_gen-prod.<profile>.yml and adds the pbench overlay.

import os
import hashlib
import json
from pathlib import Path

from team_config import read_snapshot
from worker_runtimes import ROUTE_SERVICES, engine, compose_image_ref, route_requirements, route_url, selection

TEAM = read_snapshot(os.environ["AGENT_TEAM_SNAPSHOT"]) if os.environ.get("AGENT_TEAM_SNAPSHOT") else None

WORKERS_PER_TEAM = int(os.environ.get("PBENCH_WORKERS_PER_TEAM") or 16)
if TEAM and WORKERS_PER_TEAM != len(TEAM["workers"]):
    raise ValueError("Profile worker count differs from frozen team mapping")

ALL_AGENTS = [f"worker{w}" for w in range(1, WORKERS_PER_TEAM + 1)]

# Shared anchors keep model settings, limits and board access identical across workers.
COPILOT_ENV = '''x-agent-env: &agent-env-base
  <<: *worker-env
  ANTHROPIC_BASE_URL: "${ANTHROPIC_BASE_URL:?ANTHROPIC_BASE_URL required}"
  ANTHROPIC_MODEL: "${ANTHROPIC_MODEL:-gpt-5.6-sol}"
  ANTHROPIC_API_KEY: "${ANTHROPIC_API_KEY:?ANTHROPIC_API_KEY required}"
  AGENT_KIND: "${AGENT_KIND:-copilot}"
  COPILOT_PROVIDER_TYPE: "${COPILOT_PROVIDER_TYPE:-openai}"
  COPILOT_PROVIDER_WIRE_API: "${COPILOT_PROVIDER_WIRE_API:-}"
  COPILOT_AGENT_REASONING_EFFORT: "${COPILOT_AGENT_REASONING_EFFORT:-}"
  COPILOT_PROVIDER_MAX_PROMPT_TOKENS: "${COPILOT_PROVIDER_MAX_PROMPT_TOKENS:-}"

'''

HEADER = '''
name: omcgitea

x-agent: &agent-base
  init: true
  stop_grace_period: 10m
  cgroup_parent: "${PBENCH_CGROUP_PARENT:-pbench.slice}"
  mem_limit: 64g
  memswap_limit: 64g
  image: "${AGENT_IMAGE:?AGENT_IMAGE required}"
  restart: unless-stopped
  extra_hosts:
    - "host.docker.internal:host-gateway"

x-worker-env: &worker-env
  GITEA_HOST: "http://gitea:3000"
  JOBS: "${JOBS:-8}"
  GITEA_ORG: "${ORG_NAME:?ORG_NAME required}"
  MATTERMOST_HOST: "http://mattermost:8065"
  ACP_CHILD_UID: "10000"
  ACP_CHILD_GID: "10000"
  PBENCH_WORKERS: "${PBENCH_WORKERS_PER_TEAM}"
  BOARD_SERVICE_URL: "http://board-service:8660"
  BOARD_IDS: "pbench-top"

__COPILOT_ENV__
x-mini-router: &mini-router-base
  cgroup_parent: "${PBENCH_CGROUP_PARENT:-pbench.slice}"
  mem_limit: 8g
  memswap_limit: 8g
  image: "${MINI_ROUTER_IMAGE:-omcgitea-mini-router:local}"
  restart: unless-stopped
  extra_hosts:
    - "host.docker.internal:host-gateway"

x-mini-router-env: &mini-router-env-base
  GITEA_HOST: "http://gitea:3000"
  MYSQL_DSN: "mysql://omcgitea:${MYSQL_PASSWORD}@mysql:3306/omcgitea"
  SECRET_SERVICE_URL: "http://secret-service:8650"
  SECRET_SERVICE_INTERNAL_AUTH: "${SECRET_SERVICE_INTERNAL_AUTH}"
  ACP_SOCKET_PATH: "/var/run/acp/agent.sock"
  MINI_ROUTER_PORT: "8645"
  MATTERMOST_HOST: "http://mattermost:8065"
  MINI_ROUTER_STUCK_MS: "${MINI_ROUTER_STUCK_MS:-1200000}"
  PBENCH_RUN_START_MS: "${PBENCH_RUN_START_MS:-}"
  BOARD_SERVICE_URL: "http://board-service:8660"
  BOARD_IDS: "pbench-top"
'''

# Shared services and one-shot provisioning are independent of worker activation.
INFRA = '''
services:
  gitea:
    image: docker.gitea.com/gitea:1.22.6
    restart: unless-stopped
    cgroup_parent: "${PBENCH_CGROUP_PARENT:-pbench.slice}"
    depends_on:
      mysql: { condition: service_healthy }
    ulimits:
      nofile: { soft: "${GITEA_NOFILE:-65536}", hard: "${GITEA_NOFILE:-65536}" }
    environment:
      USER_UID: "1000"
      USER_GID: "1000"
      GITEA__server__ROOT_URL: "http://gitea.${EDGE_DOMAIN:-localhost}:${EDGE_HTTP_PORT}/"
      GITEA__server__DOMAIN: "gitea.${EDGE_DOMAIN:-localhost}"
      GITEA__server__HTTP_PORT: "3000"
      GITEA__security__INSTALL_LOCK: "true"
      GITEA__service__DISABLE_REGISTRATION: "true"
      GITEA__service__REQUIRE_SIGNIN_VIEW: "false"
      GITEA__service__AUTO_WATCH_ON_CHANGES: "false"
      GITEA__service__AUTO_WATCH_NEW_REPOS: "false"
      GITEA__actions__ENABLED: "true"
      GITEA__actions__DEFAULT_ACTIONS_URL: "github"
      GITEA__database__DB_TYPE: "sqlite3"
      GITEA__database__MAX_OPEN_CONNS: "${GITEA_DB_MAX_OPEN:-100}"
      GITEA__database__MAX_IDLE_CONNS: "${GITEA_DB_MAX_IDLE:-20}"
      GITEA__database__CONN_MAX_LIFETIME: "${GITEA_DB_CONN_LIFETIME:-3600s}"
      GITEA__log__LEVEL: Info
      GITEA_ADMIN_USER: "${GITEA_ADMIN_USER:-chairman}"
      GITEA_ADMIN_PASSWORD: "${GITEA_ADMIN_PASSWORD:?GITEA_ADMIN_PASSWORD required}"
      GITEA_ADMIN_EMAIL: "chairman@${ORG_NAME}.local"
    volumes:
      - ${DATA_ROOT:-../.claude-team-data}/${PROFILE}/gitea:/data
    healthcheck:
      test: ["CMD-SHELL", "curl -fsS http://localhost:3000/api/v1/version || exit 1"]
      interval: 5s
      timeout: 5s
      retries: 60

  nginx-edge:
    image: nginx:1.27-alpine
    restart: unless-stopped
    cgroup_parent: "${PBENCH_CGROUP_PARENT:-pbench.slice}"
    depends_on:
      gitea:
        condition: service_healthy
    ports:
      - "${EDGE_HTTP_PORT}:80"
      - "${EDGE_MM_PORT}:81"
    volumes:
      - ./nginx-edge/nginx.conf:/etc/nginx/nginx.conf:ro
      - ./nginx-edge/conf.d:/etc/nginx/conf.d:ro
    healthcheck:
      test: ["CMD-SHELL", "wget -qO- --header='Host: gitea.localhost' http://127.0.0.1/api/v1/version >/dev/null 2>&1 || exit 1"]
      interval: 10s
      timeout: 5s
      retries: 12

  gitea-admin-init:
    image: docker.gitea.com/gitea:1.22.6
    restart: "no"
    cgroup_parent: "${PBENCH_CGROUP_PARENT:-pbench.slice}"
    depends_on:
      gitea:
        condition: service_healthy
    environment:
      GITEA_ADMIN_USER: "${GITEA_ADMIN_USER:-chairman}"
      GITEA_ADMIN_PASSWORD: "${GITEA_ADMIN_PASSWORD}"
      GITEA_ADMIN_EMAIL: "chairman@${ORG_NAME}.local"
    user: "1000:1000"
    volumes:
      - ${DATA_ROOT:-../.claude-team-data}/${PROFILE}/gitea:/data
    entrypoint:
      - /bin/sh
      - -c
      - |
        set -e
        cfg=/data/gitea/conf/app.ini
        export GITEA_WORK_DIR=/data/gitea
        export GITEA_CUSTOM=/data/gitea
        if gitea --config "$$cfg" admin user list 2>/dev/null | awk 'NR>1 {print $$2}' | grep -qx "$$GITEA_ADMIN_USER"; then
          echo "[admin-init] admin user $$GITEA_ADMIN_USER already exists"; exit 0;
        fi
        echo "[admin-init] creating admin user $$GITEA_ADMIN_USER";
        gitea --config "$$cfg" admin user create \\
          --username "$$GITEA_ADMIN_USER" --password "$$GITEA_ADMIN_PASSWORD" \\
          --email "$$GITEA_ADMIN_EMAIL" --admin --must-change-password=false

  bootstrap:
    build:
      context: ./bootstrap
    image: "${BOOTSTRAP_IMAGE:-omcgitea-bootstrap:local}"
    restart: "no"
    cgroup_parent: "${PBENCH_CGROUP_PARENT:-pbench.slice}"
    depends_on:
      gitea: { condition: service_healthy }
      gitea-admin-init: { condition: service_completed_successfully }
      mattermost: { condition: service_healthy }
    environment:
      GITEA_HOST: "http://gitea:3000"
      GITEA_ADMIN_USER: "${GITEA_ADMIN_USER:-chairman}"
      GITEA_ADMIN_PASSWORD: "${GITEA_ADMIN_PASSWORD}"
      GITEA_ORG: "${ORG_NAME:?ORG_NAME required}"
      AGENTS: "{AGENTS_CSV}"
      REPOS: "${REPOS:-main}"
      BOOTSTRAP_DATA_DIR: "/data"
      MATTERMOST_HOST: "http://mattermost:8065"
      MATTERMOST_ADMIN_USER: "${MATTERMOST_ADMIN_USER:-mmadmin}"
      MATTERMOST_ADMIN_PASSWORD: "${MATTERMOST_ADMIN_PASSWORD:?MATTERMOST_ADMIN_PASSWORD required}"
      MATTERMOST_ADMIN_EMAIL: "mmadmin@${ORG_NAME}.local"
      MATTERMOST_TEAM_NAME: "${ORG_NAME}"
      MATTERMOST_TEAM_DISPLAY: "${ORG_NAME}"
    volumes:
      - ${DATA_ROOT:-../.claude-team-data}/${PROFILE}:/data

  secret-service:
    build:
      context: ../secret-service
    image: "${SECRET_SERVICE_IMAGE:-omcgitea-secret-service:local}"
    restart: unless-stopped
    cgroup_parent: "${PBENCH_CGROUP_PARENT:-pbench.slice}"
    depends_on:
      bootstrap: { condition: service_completed_successfully }
    environment:
      SECRET_SERVICE_INTERNAL_AUTH: "${SECRET_SERVICE_INTERNAL_AUTH:?SECRET_SERVICE_INTERNAL_AUTH required}"
      SECRET_SERVICE_TOKENS_DIR: /data/tokens
      SECRET_SERVICE_PORT: "8650"
    volumes:
      - ${DATA_ROOT:-../.claude-team-data}/${PROFILE}/tokens:/data/tokens:ro
    expose: ["8650"]
    healthcheck:
      test: ["CMD-SHELL", "python -c \\"import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8650/healthz', timeout=2).read()==b'ok\\\\n' else 1)\\""]
      interval: 5s
      timeout: 5s
      retries: 12

  act-runner:
    image: gitea/act_runner:0.2.11
    restart: unless-stopped
    cgroup_parent: "${PBENCH_CGROUP_PARENT:-pbench.slice}"
    depends_on:
      bootstrap: { condition: service_completed_successfully }
    environment:
      GITEA_INSTANCE_URL: "http://gitea:3000"
      GITEA_RUNNER_NAME: "omcgitea-${PROFILE}-runner"
      GITEA_RUNNER_LABELS: "ubuntu-latest:docker://${AGENT_IMAGE:?AGENT_IMAGE required}"
      ACT_JOB_NETWORK: "${ACT_JOB_NETWORK:-omcgitea-${PROFILE}_default}"
      ACT_CAPACITY: "${ACT_CAPACITY:-2}"
      ACT_JOB_LIMITS: "${ACT_JOB_LIMITS:---memory=8g --memory-swap=8g --cpus=4 --pids-limit=512 --cgroup-parent=pbench.slice}"
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock
      - ${DATA_ROOT:-../.claude-team-data}/${PROFILE}/tokens:/run/omcgitea/tokens:ro
      - ${DATA_ROOT:-../.claude-team-data}/${PROFILE}/act-runner:/data
    working_dir: /data
    entrypoint:
      - /bin/sh
      - -c
      - |
        set -e
        cat > /data/config.yaml <<EOF
        runner:
          capacity: $$ACT_CAPACITY
          timeout: $${ACT_JOB_TIMEOUT:-5m}
        container:
          network: "$$ACT_JOB_NETWORK"
          options: "$$ACT_JOB_LIMITS"
          valid_volumes: []
        EOF
        if [ ! -f /data/.runner ]; then
          tok=$$(cat /run/omcgitea/tokens/runner.token)
          /usr/local/bin/act_runner register --no-interactive \\
            --instance "$$GITEA_INSTANCE_URL" --token "$$tok" \\
            --name "$$GITEA_RUNNER_NAME" --labels "$$GITEA_RUNNER_LABELS"
        fi
        exec /usr/local/bin/act_runner daemon --config /data/config.yaml

  mysql:
    image: mysql:8.4
    restart: unless-stopped
    cgroup_parent: "${PBENCH_CGROUP_PARENT:-pbench.slice}"
    command: ["--innodb-use-native-aio=0", "--max-connections=${MYSQL_MAX_CONNECTIONS:-1000}", "--innodb-buffer-pool-size=${MYSQL_INNODB_BUFFER_POOL_SIZE:-134217728}"]
    environment:
      MYSQL_ROOT_PASSWORD: "${MYSQL_ROOT_PASSWORD:?MYSQL_ROOT_PASSWORD required}"
      MYSQL_DATABASE: omcgitea
      MYSQL_USER: omcgitea
      MYSQL_PASSWORD: "${MYSQL_PASSWORD:?MYSQL_PASSWORD required}"
    volumes:
      - ${DATA_ROOT:-../.claude-team-data}/${PROFILE}/mysql:/var/lib/mysql
      - ../mini-router/sql:/docker-entrypoint-initdb.d:ro
    expose: ["3306"]
    healthcheck:
      test: ["CMD-SHELL", "mysqladmin ping -uroot -p$$MYSQL_ROOT_PASSWORD"]
      interval: 5s
      timeout: 3s
      retries: 30

  mattermost:
    image: mattermost/mattermost-team-edition:10.6
    restart: unless-stopped
    cgroup_parent: "${PBENCH_CGROUP_PARENT:-pbench.slice}"
    ulimits:
      nofile: { soft: "${MM_NOFILE:-65536}", hard: "${MM_NOFILE:-65536}" }
    environment:
      MM_SQLSETTINGS_DRIVERNAME: mysql
      MM_SQLSETTINGS_DATASOURCE: "omcgitea:${MYSQL_PASSWORD}@tcp(mysql:3306)/mattermost?charset=utf8mb4,utf8&readTimeout=30s&writeTimeout=30s"
      MM_SERVICESETTINGS_SITEURL: "${MATTERMOST_SITE_URL:-http://mattermost:8065}"
      MM_SERVICESETTINGS_ENABLELOCALMODE: "true"
      MM_SERVICESETTINGS_ENABLEUSERACCESSTOKENS: "true"
      MM_TEAMSETTINGS_ENABLEOPENSERVER: "true"
      MM_TEAMSETTINGS_MAXUSERSPERTEAM: "${MM_MAX_USERS_PER_TEAM:-200}"
      MM_SQLSETTINGS_MAXOPENCONNS: "${MM_SQL_MAX_OPEN_CONNS:-300}"
      MM_SQLSETTINGS_MAXIDLECONNS: "${MM_SQL_MAX_IDLE_CONNS:-20}"
    depends_on:
      mysql: { condition: service_healthy }
    volumes:
      - ${DATA_ROOT:-../.claude-team-data}/${PROFILE}/mattermost/data:/mattermost/data
      - ${DATA_ROOT:-../.claude-team-data}/${PROFILE}/mattermost/logs:/mattermost/logs
      - ${DATA_ROOT:-../.claude-team-data}/${PROFILE}/mattermost/config:/mattermost/config
      - ${DATA_ROOT:-../.claude-team-data}/${PROFILE}/mattermost/plugins:/mattermost/plugins
    expose: ["8065"]
    healthcheck:
      test: ["CMD-SHELL", "curl -fsS http://localhost:8065/api/v4/system/ping || exit 1"]
      interval: 10s
      timeout: 5s
      retries: 30

  board-service:
    image: "${BOARD_IMAGE:-omcgitea-board:local}"
    restart: unless-stopped
    cgroup_parent: "${PBENCH_CGROUP_PARENT:-pbench.slice}"
    depends_on:
      mysql: { condition: service_healthy }
    environment:
      MYSQL_DSN: "mysql://omcgitea:${MYSQL_PASSWORD}@mysql:3306/omcgitea"
      BOARD_LISTEN_PORT: "8660"
      BOARD_LIFECYCLE_DIR: "/data/lifecycle"
      BOARD_MEMBERS_JSON: >-
        {"pbench-top":[
{BOARD_MEMBERS}
        ]}
    volumes:
      - ${DATA_ROOT:-../.claude-team-data}/${PROFILE}/board-lifecycle:/data/lifecycle
    healthcheck:
      test: ["CMD-SHELL", "python3 -c \\"import urllib.request; urllib.request.urlopen('http://127.0.0.1:8660/healthz', timeout=2)\\""]
      interval: 10s
      timeout: 5s
      retries: 12
'''

# Each worker owns a persistent HOME and socket directory; runtime inputs are mounted.
AGENT_BLOCK = '''
  agent-__SHORT__:
    <<: *agent-base
    depends_on:
      bootstrap:
        condition: service_completed_successfully
    environment:
      <<: *agent-env-base
      AGENT_NAME: "${ORG_NAME}-__SHORT__"
      GITEA_TOKEN_FILE: "/run/omcgitea/tokens/agent-${ORG_NAME}-__SHORT__.token"
    volumes:
      - ${DATA_ROOT:-../.claude-team-data}/${PROFILE}/agents/${ORG_NAME}-__SHORT__:/opt/data
      - ${DATA_ROOT:-../.claude-team-data}/${PROFILE}/acp/${ORG_NAME}-__SHORT__:/var/run/acp
      - ${DATA_ROOT:-../.claude-team-data}/${PROFILE}/tokens/agent-${ORG_NAME}-__SHORT__.token:/run/omcgitea/tokens/agent-${ORG_NAME}-__SHORT__.token:ro
      - ${DATA_ROOT:-../.claude-team-data}/${PROFILE}/tokens/agent-${ORG_NAME}-__SHORT__-mm.token:/run/omcgitea/tokens/agent-${ORG_NAME}-__SHORT__-mm.token:ro
      - ${PBENCH_BIN:-/dev/null}:/opt/pbench/executable:ro
      - ../prompts/agents.txt:/opt/omcgitea/prompts/agents.md:ro
      - ../prompts/pbench-brief.txt:/opt/omcgitea/prompts/pbench-brief.md:ro
      - ../agent/config/copilot-deny-tools.json:/opt/omcgitea/config/copilot-deny-tools.json:ro
      - ../agent/config/mcp.json.tmpl:/opt/omcgitea/config/mcp.json.tmpl:ro
      - ../board-service/mcp.cjs:/opt/mcp-board.cjs:ro
      - ../mini-router/mcp-notice-shim.cjs:/opt/mcp-notice-shim.cjs:ro
      - ../agent/acp-bridge.py:/opt/omcgitea/acp-bridge.py:ro
      - ../agent/archive.py:/opt/omcgitea/archive.py:ro
'''

# Mount the worker's socket/backlog plus its read-only Gitea password, not all HOME.
ROUTER_BLOCK = '''
  mini-router-__SHORT__:
    <<: *mini-router-base
    depends_on:
      mysql:
        condition: service_healthy
      secret-service:
        condition: service_healthy
      agent-__SHORT__:
        condition: service_started
    environment:
      <<: *mini-router-env-base
      AGENT_NAME: "${ORG_NAME}-__SHORT__"
      GITEA_PASSWORD_FILE: "/run/omcgitea/tokens/agent-${ORG_NAME}-__SHORT__.password"
    volumes:
      - ${DATA_ROOT:-../.claude-team-data}/${PROFILE}/acp/${ORG_NAME}-__SHORT__:/var/run/acp:ro
      - ${DATA_ROOT:-../.claude-team-data}/${PROFILE}/agents/${ORG_NAME}-__SHORT__/home/group-messages:/opt/data/home/group-messages
      - ${DATA_ROOT:-../.claude-team-data}/${PROFILE}/tokens/agent-${ORG_NAME}-__SHORT__.password:/run/omcgitea/tokens/agent-${ORG_NAME}-__SHORT__.password:ro
    expose: ["8645"]
    healthcheck:
      test: ["CMD-SHELL", "wget -qO- http://127.0.0.1:8645/healthz >/dev/null 2>&1 || exit 1"]
      interval: 15s
      timeout: 5s
      retries: 6
'''

# This component is emitted only for teams that use the existing upstream.
UPSTREAM_EGRESS = r'''
  egress-proxy:
    # Inject the real model credential here; workers use a local proxy credential.
    image: python:3.13-slim
    restart: unless-stopped
    cgroup_parent: pbench.slice
    networks:
      - default
      - egress
    environment:
      UPSTREAM: "${PBENCH_LLM_UPSTREAM:?PBENCH_LLM_UPSTREAM required (the real LLM VM)}"
      LISTEN_PORT: "4180"
      LISTEN_HOST: "0.0.0.0"
      UPSTREAM_AUTH_TOKEN: "${UPSTREAM_AUTH_TOKEN:-}"
      UPSTREAM_AUTH_STYLE: "${UPSTREAM_AUTH_STYLE:-bearer}"
      UPSTREAM_RETRY_ATTEMPTS: "${UPSTREAM_RETRY_ATTEMPTS:-4}"
    volumes:
      - ../scripts/strip_metadata_proxy.py:/opt/strip_metadata_proxy.py:ro
    command: ["python3", "/opt/strip_metadata_proxy.py"]
    healthcheck:
      test: ["CMD-SHELL", "python3 -c \"import urllib.request,sys; urllib.request.urlopen('http://127.0.0.1:4180/healthz', timeout=2); sys.exit(0)\" 2>/dev/null || python3 -c \"import socket,sys; s=socket.socket(); s.settimeout(2); sys.exit(0 if s.connect_ex(('127.0.0.1',4180))==0 else 1)\""]
      interval: 10s
      timeout: 5s
      retries: 12

'''

# Only workers opting into the paid route share its internal interface.
OPENAI_EGRESS = '''
  openai-egress:
    image: python:3.13-slim
    restart: unless-stopped
    cgroup_parent: "${PBENCH_CGROUP_PARENT:-pbench.slice}"
    networks: [direct-workers, egress]
    environment:
      OPENAI_ALLOWED_MODELS: __MODELS__
    volumes:
      - ../tools/llm/openai_egress.py:/opt/openai_egress.py:ro
      - "${OPENAI_API_KEY_FILE:?openai route requires OPENAI_API_KEY_FILE}:/run/secrets/openai-key:ro"
    command: ["python3", "-B", "/opt/openai_egress.py"]
    healthcheck:
      test: ["CMD", "python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:4180/healthz')"]
      interval: 5s
      timeout: 3s
      retries: 12
'''

def provider_fields(worker):
    return {k: v for k, v in worker.items() if k not in ("agent", "runtime", "route")}


def team_overrides(worker):
    provider = worker["endpoint"]
    service = "llm-" + hashlib.sha256(
        json.dumps(provider_fields(worker), sort_keys=True).encode()
    ).hexdigest()[:10]
    base = f"http://{service}:4180"
    if provider and worker["provider_type"] == "openai":
        base += "/openai/v1"
    env = {
        "ANTHROPIC_MODEL": worker["model"],
        "COPILOT_PROVIDER_TYPE": worker["provider_type"],
        "COPILOT_PROVIDER_WIRE_API": worker["wire_api"],
        "COPILOT_PROVIDER_MODEL_ID": worker["model"],
        "COPILOT_PROVIDER_WIRE_MODEL": worker["wire_model"],
        "COPILOT_PROVIDER_AZURE_API_VERSION": worker["api_version"],
        "COPILOT_AGENT_REASONING_EFFORT": worker["reasoning_effort"],
        "COPILOT_PROVIDER_MAX_PROMPT_TOKENS": str(worker["max_prompt_tokens"]),
    }
    env["ANTHROPIC_BASE_URL"] = base if provider else (os.environ.get("PBENCH_AGENT_BASE_URL") or "http://egress-proxy:4180/v1")
    environment = "".join(f"      {key}: {json.dumps(value)}\n" for key, value in env.items())
    return environment, service


def build():
    # Bootstrap identities, board membership and service names use the same worker list.
    if os.environ.get("AGENSH_PROFILE_SPEC") and not TEAM:
        raise ValueError("worker profiling requires an explicit team")
    agents_csv = ",".join(f"${{ORG_NAME}}-{s}" for s in ALL_AGENTS)
    out = []
    routes = route_requirements(TEAM)
    copilot_env = COPILOT_ENV if routes.copilot else ''
    if not routes.worker_base:
        # Explicit Azure endpoints supply their own per-worker base URL.
        copilot_env = '\n'.join(line for line in copilot_env.splitlines() if not line.startswith('  ANTHROPIC_BASE_URL:'))
    out.append(HEADER.replace('__COPILOT_ENV__', copilot_env))
    members = ",\n".join(f'          "${{ORG_NAME}}-{s}"' for s in ALL_AGENTS)
    out.append(INFRA.replace("{AGENTS_CSV}", agents_csv)
               .replace("{BOARD_MEMBERS}", members))
    plan_path = os.environ.get("AGENSH_TOPOLOGY_PLAN")
    topology = json.loads(Path(plan_path).read_text()) if plan_path else None
    for index, short in enumerate(ALL_AGENTS):
        block = AGENT_BLOCK.replace("__SHORT__", short)
        if TEAM:
            worker = TEAM["workers"][index]
            if topology:
                role = topology["roles"][worker["agent"]]
                if role != "peer":
                    source = topology["prompts"][role]["path"]
                    block = block.replace("../prompts/agents.txt:/opt/omcgitea/prompts/agents.md:ro",
                                          json.dumps(f"{source}:/opt/omcgitea/prompts/agents.md:ro"))
            kind, route = selection(worker)
            if kind == "copilot":
                environment, service = team_overrides(worker)
                block = block.replace("      <<: *agent-env-base\n", "      <<: *agent-env-base\n" + environment)
            else:
                service = ROUTE_SERVICES[route]
                values = {"AGENT_KIND": kind, "WORKER_ROUTE": route, "WORKER_MODEL": worker["model"],
                          "WORKER_BASE_URL": route_url(route), "WORKER_EFFORT": worker["reasoning_effort"]}
                block = block.replace("      <<: *agent-env-base\n", "      <<: *worker-env\n" + "".join(
                    f"      {k}: {json.dumps(v)}\n" for k, v in values.items()))
                image = compose_image_ref(kind)
                block = block.replace("    <<: *agent-base\n", f'    <<: *agent-base\n    image: "{image}"\n')
                if route == "openai":
                    block = block.replace("    depends_on:", "    networks: [default, direct-workers]\n    depends_on:", 1)
            if worker["endpoint"] or route != "legacy":
                block = block.replace("    depends_on:\n", f"    depends_on:\n      {service}:\n        condition: service_healthy\n", 1)
        if os.environ.get("AGENSH_PROFILE_SPEC"):
            from worker_profiling import worker_block
            block = worker_block(block, json.loads(os.environ['AGENSH_PROFILE_SPEC']), worker, index+1, len(ALL_AGENTS))
        out.append(block)
    if TEAM:
        services = set()
        for worker in TEAM["workers"]:
            _, service = team_overrides(worker)
            if not worker["endpoint"] or service in services:
                continue
            services.add(service)
            provider = json.dumps(provider_fields(worker))
            out.append(f'''
  {service}:
    image: omcgitea-azure-egress:local
    build:
      context: ..
      dockerfile: tools/llm/Dockerfile
    cgroup_parent: "${{PBENCH_CGROUP_PARENT:-pbench.slice}}"
    networks: [default, egress]
    environment:
      LLM_PROVIDER: {json.dumps(provider)}
    volumes:
      - "${{AZURE_AUTH_DIR:?AZURE_AUTH_DIR required}}:/auth:ro"
    healthcheck:
      test: ["CMD", "python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:4180/healthz', timeout=2)"]
      interval: 5s
      timeout: 3s
      retries: 12
''')
    if routes.upstream:
        out.append(UPSTREAM_EGRESS)
    if routes.direct:
        models = sorted({w["wire_model"] for w in TEAM["workers"] if w.get("route") == "openai"})
        out.append(OPENAI_EGRESS.replace("__MODELS__", json.dumps(json.dumps(models))))
    # A site overlay may adjust either gateway's resources. Keep an unselected
    # gateway's partial override outside the active model (no image or credentials).
    for inactive in sorted(set(ROUTE_SERVICES.values()) - routes.gateways):
        out.append(f"\n  {inactive}:\n    profiles: [unselected-model-route]\n")
    for i, short in enumerate(ALL_AGENTS):
        block = ROUTER_BLOCK.replace("__SHORT__", short)
        if TEAM and TEAM["workers"][i].get("runtime", "copilot") != "copilot":
            w = TEAM["workers"][i]
            kind, route = selection(w)
            extra = f"      AGENT_KIND: {kind}\n      WORKER_ROUTE: {route}\n"
            if engine(w).fixed_title:
                extra += f'      ACP_SESSION_TITLE: "${{ORG_NAME}}-{short}"\n'
            block = block.replace("      <<: *mini-router-env-base\n", "      <<: *mini-router-env-base\n" + extra)
        out.append(block)
    out.append("\nnetworks:\n  egress: {}\n")
    if routes.direct:
        out.append("  direct-workers: { internal: true }\n")
    return "".join(out)

if __name__ == "__main__":
    print(build())
