#!/usr/bin/env bash
# Opt-in; never replaces a Copilot or Actions-runner image.
set -euo pipefail
cd "$(dirname "$0")/.."
task=${1:?usage: build_codex_worker.sh org__task.revision}
key=$(python3 -B tools/pbench_task.py "$task")
args=()
[[ -z ${CODEX_CLI_VERSION+x} ]] || args+=(--build-arg "CODEX_CLI_VERSION=$CODEX_CLI_VERSION")
[[ -z ${CODEX_ACP_VERSION+x} ]] || args+=(--build-arg "CODEX_ACP_VERSION=$CODEX_ACP_VERSION")
exec docker build "${args[@]}" -f agent/runtimes/codex/Dockerfile --build-arg "TASK_IMAGE=programbench/${task/__/_1776_}:task_cleanroom_v6" \
    -t "omcgitea-agent-$key:${TAG:-pbench}-codex" .
