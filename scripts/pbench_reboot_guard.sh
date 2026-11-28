#!/usr/bin/env bash
# Stop all running omcgitea-* Compose projects, assuming they are orphaned after boot.
# Driver liveness is not checked; profile data is preserved.
# PBENCH_GUARD_DRY_RUN=1 lists affected projects without stopping containers.
set -u
ROOT="${PBENCH_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
LOG="${PBENCH_GUARD_LOG:-${PBENCH_OUTPUT_DIR:-$ROOT/out}/reboot-guard.log}"
DRY="${PBENCH_GUARD_DRY_RUN:-0}"

DOCKER="docker"
command -v sudo >/dev/null 2>&1 && DOCKER="sudo docker"

projects=$($DOCKER ps --format '{{.Label "com.docker.compose.project"}}' 2>/dev/null \
           | grep -E '^omcgitea-' | sort -u)

if [ "$DRY" = "1" ]; then
    printf '%s\n' "$projects"
    exit 0
fi

mkdir -p "$(dirname "$LOG")" 2>/dev/null || true
say() { echo "[reboot-guard $(date -u +%FT%TZ)] $*" | tee -a "$LOG"; }

if [ -z "$projects" ]; then
    say "no omcgitea stacks running; nothing to do"
    exit 0
fi

say "found $(printf '%s\n' "$projects" | grep -c .) orphaned stack(s) after boot:"
printf '%s\n' "$projects" | sed 's/^/    /' | tee -a "$LOG"

down_project() (
    local p="$1" matches
    cd "$ROOT" || return 1
    if [ -n "${AGENSH_STORAGE_ROOT:-}" ]; then
        # A reboot loses the launch environment, not the prepared files.
        shopt -s nullglob
        matches=("$AGENSH_STORAGE_ROOT"/.infra/launches/*/profiles/".env.$p")
        [ "${#matches[@]}" -eq 1 ] || return 1
        ENV_DIR="${matches[0]%/*}"
        export ENV_DIR PBENCH_COMPOSE_DIR="${ENV_DIR%/*}/generated" PBENCH_FROZEN_COMPOSE=1
    fi
    timeout 300 make down PROFILE="$p"
)

for proj in $projects; do
    profile="${proj#omcgitea-}"
    n=$($DOCKER ps -q --filter "label=com.docker.compose.project=$proj" 2>/dev/null | grep -c . || true)
    say "stopping $proj ($n containers, profile=$profile) — data preserved"
    if ! down_project "$profile" >>"$LOG" 2>&1; then
        # Label-scoped fallback handles projects whose generated Compose files are gone.
        say "WARN: make down failed for $proj; stopping its containers by label"
        ids=$($DOCKER ps -q --filter "label=com.docker.compose.project=$proj" 2>/dev/null)
        [ -n "$ids" ] && $DOCKER stop -t 10 $ids >>"$LOG" 2>&1 || true
    fi
done

say "done; the sweep driver did not survive the reboot, so these were orphans"
say "to resume: re-run the sweep driver — pbench_chain.sh salvages an interrupted task"
