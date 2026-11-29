#!/bin/bash
# Same identity, workspace, prompt and socket as the native Copilot worker.
set -euo pipefail
umask 077
[[ ${AGENT_KIND:-} == codex ]] || { echo 'wrong worker image/runtime' >&2; exit 1; }
case "${WORKER_ROUTE:-}:${WORKER_BASE_URL:-}" in
    ghc:http://egress-proxy:4180/v1|openai:http://openai-egress:4180/v1) ;;
    *) echo 'invalid Codex route/gateway pairing' >&2; exit 1 ;;
esac
: "${AGENT_NAME:?}" "${WORKER_MODEL:?}" "${WORKER_BASE_URL:?}" "${WORKER_ROUTE:?}"
: "${ACP_CHILD_UID:?}" "${ACP_CHILD_GID:?}"
export AGENT_HOME="${AGENT_HOME:-/opt/data}" HOME="${AGENT_HOME:-/opt/data}/home"
export CODEX_HOME="$HOME/.codex" GITEA_HOST="${GITEA_HOST:-http://gitea:3000}"
export GITEA_TOKEN MATTERMOST_TOKEN MATTERMOST_HOST="${MATTERMOST_HOST:-}" BOARD_SERVICE_URL="${BOARD_SERVICE_URL:-}"
export AGENT_NODE=/opt/agentrt/bin/node MCP_TOOL_TIMEOUT_MS=180000
export NO_BROWSER=1 MODEL_PROVIDER=agensh CODEX_PATH=/opt/codex/run-codex
# The only worker token is a local placeholder; the gateway owns upstream auth.
export AGENSH_GATEWAY_KEY=local-proxy-no-auth
unset OPENAI_API_KEY CODEX_API_KEY OPENAI_BASE_URL DEFAULT_AUTH_REQUEST CODEX_CONFIG
export INITIAL_AGENT_MODE=workspace-write
if [[ ${1:-} == prepare ]]; then
    [[ $(id -u) != 0 ]] || exit 1
    git config --global credential.helper store
    git config --global user.name "$AGENT_NAME"
    git config --global user.email "$AGENT_NAME@omcgitea.local"
    git config --global init.defaultBranch main
    git config --global safe.directory '*'
    printf 'http://%s:%s@%s\n' "$AGENT_NAME" "$GITEA_TOKEN" "${GITEA_HOST#*://}" > "$HOME/.git-credentials"
    export PBENCH_BRIEF="$(cat /opt/omcgitea/prompts/pbench-brief.md)"
    envsubst < /opt/omcgitea/prompts/agents.md > /work/AGENTS.md
    exec python3 -B /opt/codex/configure.py
fi
GITEA_TOKEN=$(cat "${GITEA_TOKEN_FILE:?}")
MATTERMOST_TOKEN=$(cat "${MATTERMOST_TOKEN_FILE:-/run/omcgitea/tokens/agent-${AGENT_NAME}-mm.token}")
install -d -o "$ACP_CHILD_UID" -g "$ACP_CHILD_GID" "$HOME" /work /var/run/acp
setpriv --reuid="$ACP_CHILD_UID" --regid="$ACP_CHILD_GID" --clear-groups "$0" prepare
cd /work
exec /opt/omcgitea/acp-bridge.py /var/run/acp/agent.sock 10000 10000 -- \
    "$AGENT_NODE" /opt/codex/node_modules/@agentclientprotocol/codex-acp/dist/index.js
