# Extend a ProgramBench cleanroom with Codex ACP and the organization's MCP tools.
# Build from the repository root so board-service/ and prompts/ are available.
ARG TASK_IMAGE
ARG AGENT_BASE_IMAGE=omcgitea-agent-base:pbench
ARG NODE_IMAGE=node:22.23.3-bookworm-slim@sha256:3ed98443660ff48413b5af19ecefce3b9d50845a901a43420d47cc63a9fddbe9

FROM ${AGENT_BASE_IMAGE} AS mcp_src

FROM ${NODE_IMAGE} AS node_src

FROM ${TASK_IMAGE}

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl git jq gettext-base openssh-client sudo procps util-linux bubblewrap \
    && rm -rf /var/lib/apt/lists/*

# Keep the agent's Node runtime separate from the task image's toolchain.
COPY --from=node_src /usr/local/bin/node /opt/agentrt/bin/node
COPY --from=node_src /usr/local/lib/node_modules /opt/agentrt/lib/node_modules
RUN ln -sf /opt/agentrt/lib/node_modules/npm/bin/npm-cli.js /opt/agentrt/bin/npm \
    && chmod +x /opt/agentrt/bin/node /opt/agentrt/bin/npm \
    && /opt/agentrt/bin/node --version

COPY --from=mcp_src /usr/local/bin/gitea-mcp /usr/local/bin/gitea-mcp
RUN chmod +x /usr/local/bin/gitea-mcp

ARG MATTERMOST_MCP_VERSION=0.5.1
RUN curl -LsSf https://astral.sh/uv/install.sh | sh \
    && /root/.local/bin/uv tool install --no-cache "mcp-server-mattermost==${MATTERMOST_MCP_VERSION}" \
    && cp /root/.local/bin/mcp-server-mattermost /usr/local/bin/mcp-server-mattermost \
    && chmod 0711 /root

# As with COPILOT_CLI_VERSION, callers can override either package at image build time.
ARG CODEX_CLI_VERSION=0.172.0
ARG CODEX_ACP_VERSION=2.12.1
LABEL io.agensh.codex.cli-version="${CODEX_CLI_VERSION}" \
      io.agensh.codex.acp-version="${CODEX_ACP_VERSION}"
RUN export PATH=/opt/agentrt/bin:$PATH && mkdir -p /opt/codex && cd /opt/codex \
    && npm init -y >/dev/null \
    && npm install --save-exact --omit=dev --ignore-scripts --no-audit --no-fund \
       "@openai/codex@${CODEX_CLI_VERSION}" "@agentclientprotocol/codex-acp@${CODEX_ACP_VERSION}" \
    && node -e 'for (const [pkg, arg] of [["@openai/codex","CODEX_CLI_VERSION"],["@agentclientprotocol/codex-acp","CODEX_ACP_VERSION"]]) { if(require("./node_modules/"+pkg+"/package.json").version !== process.env[arg]) throw Error(arg+" must be an exact installed version"); }' \
    && node_modules/.bin/codex --version && node_modules/.bin/codex-acp --version
COPY agent/runtimes/codex/configure.py agent/runtimes/codex/run-codex /opt/codex/
COPY board-service/mcp.cjs /opt/mcp-board.cjs
COPY prompts/agents.txt       /opt/omcgitea/prompts/agents.md
COPY prompts/pbench-brief.txt /opt/omcgitea/prompts/pbench-brief.md
COPY agent/config/         /opt/omcgitea/config/
COPY agent/runtimes/codex/entrypoint.sh   /opt/omcgitea/entrypoint.sh
COPY agent/acp-bridge.py   /opt/omcgitea/acp-bridge.py
COPY agent/archive.py      /opt/omcgitea/archive.py
RUN chmod +x /opt/omcgitea/entrypoint.sh /opt/omcgitea/acp-bridge.py

ENV AGENT_HOME=/opt/data \
    AGENT_KIND=codex \
    AGENT_NODE=/opt/agentrt/bin/node
ENTRYPOINT ["/opt/omcgitea/entrypoint.sh"]
