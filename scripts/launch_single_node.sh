#!/usr/bin/env bash
# Preflight the recorded team configuration, then launch tasks sequentially.
# lib_launch.sh runs each inference phase and overlaps its evaluation with the next.

set -u
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# With options, prepare this run first. The isolated execution phase comes
# back to this same launcher without arguments, using the generated profile.
if (( $# )); then
    # Parse --storage-root before looking up any machine-specific helpers.
    exec python3 -B "$ROOT/tools/prepare_launch.py" "$@"
fi

cd "$ROOT" || { echo "FATAL: cannot cd $ROOT" >&2; exit 1; }
command -v rsync >/dev/null || { echo "FATAL: rsync is required for task output archiving" >&2; exit 1; }
MODE=single-node
TASKS="${TASKS:-jgm__pandoc.5caad90 gromacs__gromacs.665ea4c universal-ctags__ctags.243595e php__php-src.c891263 ffmpeg__ffmpeg.360a402}"
HOURS="${HOURS:-6}"
if [ -n "${AGENT_CONFIG:-}" ]; then
    WORKERS="$(python3 "$ROOT/tools/team_config.py" count "$AGENT_CONFIG")" || exit 1
    export AGENT_CONFIG
    if [ -z "${RUN_ID:-}" ]; then
        RUN_ID="$(python3 "$ROOT/tools/team_config.py" run-id "$AGENT_CONFIG")" || exit 1
    fi
    export RUN_ID
fi
WORKERS="${WORKERS:-8}"
source "$ROOT/scripts/lib_launch.sh"
source "$ROOT/scripts/lib_pbench_images.sh"
mkdir -p "$TRAJ_ROOT" "$PBENCH_OUTPUT_DIR"

pv() { awk -F= -v k="$2" '$1==k{print substr($0, length(k) + 2); exit}' "$ENV_DIR/.env.$1"; }
n_tasks=$(wc -w <<<"$TASKS")

log "preflight over $n_tasks tasks, run $SUFFIX"

for task in $TASKS; do
    scrub_shadowed_env "$ENV_DIR/.env.$(task_profile "$task")"
done

fail=0
# Check every selected profile before starting task stacks; image probes use containers.
refuse_double_launch || fail=1
for task in $TASKS; do
    p="$(task_profile "$task")"
    [ -f "$ENV_DIR/.env.$p" ] || { log "FATAL: $ENV_DIR/.env.$p missing — run scripts/pbench_gen_env.sh"; fail=1; continue; }
    if [ "${PBENCH_FROZEN_COMPOSE:-0}" = 1 ]; then
        make -s compose-ready PROFILE="$p" || { log "FATAL: changed or missing prepared configuration: $p"; exit 1; }
    fi

    o="$(pv "$p" PBENCH_ORCHESTRATOR)"
    [ "${o:-compose}" = "compose" ] || { log "FATAL: .env.$p supports single-node Compose only"; fail=1; }
    [ "${PBENCH_ORCHESTRATOR:-compose}" = "compose" ] || { log "FATAL: PBENCH_ORCHESTRATOR supports single-node Compose only"; fail=1; }

    img="$(pv "$p" AGENT_IMAGE)"
    [ -n "$img" ] || { log "FATAL: .env.$p AGENT_IMAGE missing"; fail=1; continue; }
    sudo docker image inspect "$img" >/dev/null 2>&1 || { log "FATAL: image missing: $img"; fail=1; }
    if [ -n "$(pv "$p" AGENT_TEAM_SNAPSHOT)" ]; then
        python3 - "$ROOT" "$(pv "$p" AGENT_TEAM_SNAPSHOT)" "${AGENT_CONFIG:-}" "$WORKERS" <<'PY' || fail=1
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]) / "tools"))
from team_config import load, read_snapshot
team = read_snapshot(sys.argv[2])
if len(team["workers"]) != int(sys.argv[4]):
    raise SystemExit("FATAL: team worker count differs from launcher")
if not sys.argv[3] or load(sys.argv[3]) != team:
    raise SystemExit("FATAL: AGENT_CONFIG must match the profile's frozen team config")
PY
    else
    [ -z "${AGENT_CONFIG:-}" ] || { log "FATAL: .env.$p has no frozen team config — regenerate it with AGENT_CONFIG"; fail=1; }
    [ "$(pv "$p" AGENT_KIND)" = copilot ] || { log "FATAL: invalid legacy runtime"; fail=1; }
    m="$(pv "$p" ANTHROPIC_MODEL)"
    [ "$m" = "gpt-5.6-sol" ] || { log "FATAL: .env.$p ANTHROPIC_MODEL=$m expected gpt-5.6-sol"; fail=1; }
    w="$(pv "$p" COPILOT_PROVIDER_WIRE_API)"
    [ "$w" = "responses" ] || { log "FATAL: .env.$p COPILOT_PROVIDER_WIRE_API='$w' expected responses"; fail=1; }
    r="$(pv "$p" COPILOT_AGENT_REASONING_EFFORT)"
    [ "$r" = "high" ] || { log "FATAL: .env.$p COPILOT_AGENT_REASONING_EFFORT='$r' expected high"; fail=1; }
    m="$(pv "$p" COPILOT_PROVIDER_MAX_PROMPT_TOKENS)"
    [ "$m" = "272000" ] || { log "FATAL: .env.$p COPILOT_PROVIDER_MAX_PROMPT_TOKENS='$m' expected 272000"; fail=1; }
    fi

    gw="$(pv "$p" PBENCH_WORKERS_PER_TEAM)"
    [ "$gw" = "$WORKERS" ] || { log "FATAL: .env.$p PBENCH_WORKERS_PER_TEAM=$gw expected $WORKERS"; fail=1; }
    sn="$(pv "$p" PBENCH_SUBNET_DEFAULT)"
    python3 -c "
import ipaddress,sys
n=ipaddress.ip_network('$sn'); need=2*int('${WORKERS:-0}' or 0)+8
sys.exit(0 if n.num_addresses-2 >= need else 1)
" 2>/dev/null || { log "FATAL: .env.$p PBENCH_SUBNET_DEFAULT=$sn too small for $WORKERS workers (need $((2*WORKERS+8)) IPs)"; fail=1; }

    cleanroom_tag="$(pbench_cleanroom_tag "$ENV_DIR/.env.$p")" || { fail=1; continue; }
    ci="${PROGRAMBENCH_DOCKER_ORG:-programbench}/${task/__/_1776_}:$cleanroom_tag"
    sudo docker image inspect "$ci" >/dev/null 2>&1 || { log "FATAL: cleanroom missing: $ci"; fail=1; }

    dd="$(pv "$p" DATA_ROOT)"; dd="${dd:-$ROOT/.claude-team-data}/$p"
    if [ -d "$dd" ] && [ -n "$(sudo ls -A "$dd" 2>/dev/null)" ]; then
        log "FATAL: $dd is not empty — once its trajectory is exported, run make clean PROFILE=$p"; fail=1
    fi
    left="$(unfinished_runs "$PBENCH_OUTPUT_DIR/$p" | tr '\n' ' ')"
    [ -z "$left" ] || { log "FATAL: out/$p holds unfinished run(s): $left— archive them first"; fail=1; }
done

declare -A verified_inputs=()
stale_img() {
    # Detect source edits newer than the image, excluding installed dependencies.
    local img="$1" label="$2"; shift 2
    [ -z "${verified_inputs[$img:$label]:-}" ] || return 0
    sudo docker image inspect "$img" >/dev/null 2>&1 || { log "FATAL: image missing: $img"; return 1; }
    local built newest
    built=$(sudo docker image inspect "$img" --format '{{.Created}}')
    built=$(date -d "$built" +%s 2>/dev/null) || return 0
    newest=$(find "$@" \( -name node_modules -o -name __pycache__ \) -prune -o -type f -printf '%T@\n' 2>/dev/null \
             | cut -d. -f1 | sort -rn | head -1)
    [ -n "$newest" ] || return 0
    if [ "$newest" -gt "$built" ]; then
        log "FATAL: $img built $(date -d @$built -u +%m-%d\ %H:%M) but $label changed $(date -d @$newest -u +%m-%d\ %H:%M) — rebuild it"
        return 1
    fi
    log "image OK: $img is newer than $label"
    verified_inputs["$img:$label"]=1
}
BS="$ROOT/board-service"; MR="$ROOT/mini-router"
for task in $TASKS; do
    p="$(task_profile "$task")"
    board_img="$(pv "$p" BOARD_IMAGE)"
    router_img="$(pv "$p" MINI_ROUTER_IMAGE)"
    stale_img "${board_img:-omcgitea-board:local}" board-service/ \
        "$BS/Dockerfile" "$BS/requirements.txt" "$BS"/*.py || fail=1
    stale_img "${router_img:-omcgitea-mini-router:local}" mini-router/ \
        "$MR/Dockerfile" "$MR/package.json" "$MR/package-lock.json" "$MR/tsconfig.json" \
        "$MR/src" || fail=1
    bootstrap_img="$(pv "$p" BOOTSTRAP_IMAGE)"
    secret_img="$(pv "$p" SECRET_SERVICE_IMAGE)"
    stale_img "${bootstrap_img:-omcgitea-bootstrap:local}" bootstrap/ \
        "$ROOT/docker/bootstrap/Dockerfile" "$ROOT/docker/bootstrap/bootstrap.sh" || fail=1
    stale_img "${secret_img:-omcgitea-secret-service:local}" secret-service/ \
        "$ROOT/secret-service/Dockerfile" "$ROOT/secret-service/main.py" || fail=1
done
if [ -n "${AGENT_CONFIG:-}" ] && grep -q '"endpoint"' "$AGENT_CONFIG"; then
    stale_img omcgitea-azure-egress:local tools/llm/ "$ROOT/tools/llm" "$ROOT/.dockerignore" || fail=1
fi

for task in $TASKS; do
    p="$(task_profile "$task")"; img="$(pv "$p" AGENT_IMAGE 2>/dev/null)"
    snapshot="$(pv "$p" AGENT_TEAM_SNAPSHOT)"
    if [ -n "$snapshot" ]; then
        checks="$(python3 -B "$ROOT/tools/team_config.py" image-checks "$snapshot")" || exit 1
    else
        checks="AGENT_IMAGE agent/entrypoint.sh /usr/local/bin/copilot-wrapped"
    fi
    while read -r key source binaries; do
        image="$(pv "$p" "$key")"
        image_file_matches "$image" /opt/omcgitea/entrypoint.sh "$ROOT/$source" || {
            log "FATAL: $image does not bake this checkout's $source"; fail=1; }
        for binary in $binaries; do
            sudo docker run --pull never --rm --network none --entrypoint test "$image" -x "$binary" || {
                log "FATAL: $image missing $binary"; fail=1; }
        done
    done <<< "$checks"
    if [ -n "$snapshot" ]; then
        files="$(python3 -B "$ROOT/tools/team_config.py" image-files "$snapshot")" || exit 1
        while read -r key target source; do
            [ -n "$key" ] || continue
            image="$(pv "$p" "$key")"
            image_file_matches "$image" "$target" "$ROOT/$source" || { log "FATAL: stale $image:$target"; fail=1; }
        done <<< "$files"
    fi
done

PBENCH_SLICE="${PBENCH_SLICE:-pbench.slice}"
PBENCH_REBOOT_GUARD_UNIT="${PBENCH_REBOOT_GUARD_UNIT:-pbench-reboot-guard.service}"
sm="$(systemctl show "$PBENCH_SLICE" -p MemoryMax --value 2>/dev/null)"
case "$sm" in
    ''|infinity)
        if [ "${PBENCH_SKIP_HOST_GUARDS:-0}" = "1" ]; then
            log "WARN: $PBENCH_SLICE has no MemoryMax — skipped by PBENCH_SKIP_HOST_GUARDS=1"
        else
            log "FATAL: $PBENCH_SLICE has no MemoryMax"; fail=1
        fi ;;
    *) log "$PBENCH_SLICE MemoryMax=$sm ($(( sm / 1073741824 )) GiB)" ;;
esac

if [ "$(systemctl is-enabled "$PBENCH_REBOOT_GUARD_UNIT" 2>/dev/null)" = "enabled" ]; then
    log "reboot guard enabled — a maintenance reboot will stop stacks cleanly"
else
    if [ "${PBENCH_SKIP_HOST_GUARDS:-0}" = "1" ]; then
        log "WARN: $PBENCH_REBOOT_GUARD_UNIT not enabled — skipped by PBENCH_SKIP_HOST_GUARDS=1 (a maintenance reboot will kill stacks mid-run)"
    else
        log "FATAL: $PBENCH_REBOOT_GUARD_UNIT not enabled (see docker/pbench-reboot-guard.service)"; fail=1
    fi
fi

[ "$fail" = 0 ] || { log "preflight failed before model probes; no experiment launched"; exit 1; }
TOOLSPROBE='[{"type":"function","name":"read_file","description":"r","parameters":{"type":"object","properties":{"p":{"type":"string"}}}}]'
# Exercise the actual Responses route with tools and the configured reasoning level.
probed=""
for task in $TASKS; do
    p="$(task_profile "$task")"
    [ -f "$ENV_DIR/.env.$p" ] || continue
    if [ -n "$(pv "$p" AGENT_TEAM_SNAPSHOT)" ]; then
        if [ "$probed" != "team" ]; then
            AZURE_CONFIG_DIR="$(pv "$p" AZURE_AUTH_DIR)" python3 -m tools.llm.preflight \
                "$AGENT_CONFIG" "$ENV_DIR/.env.$p" || fail=1
            probed="team"
        fi
        continue
    fi
    U="$(pv "$p" PBENCH_LLM_UPSTREAM)"
    K="$(pv "$p" UPSTREAM_AUTH_TOKEN)"
    M="$(pv "$p" ANTHROPIC_MODEL)"
    R="$(pv "$p" COPILOT_AGENT_REASONING_EFFORT)"
    case "$probed" in *"|$U|"*) continue;; esac
    probed="$probed|$U|"
    code=$(upstream_auth_header "$(pv "$p" UPSTREAM_AUTH_STYLE)" "$K" \
        | curl -sS -o /dev/null -w '%{http_code}' --max-time 90 \
        -H @- -H 'content-type: application/json' \
        -X POST "$U/v1/responses" \
        -d "{\"model\":\"$M\",\"input\":\"ok\",\"reasoning\":{\"effort\":\"$R\"},\"tools\":$TOOLSPROBE,\"max_output_tokens\":2000}" 2>/dev/null)
    host="${U#*://}"
    [ "$code" = "200" ] && log "upstream OK [$p] ${host%%/*} $M effort=$R -> HTTP 200" \
                        || { log "FATAL: upstream [$p] ${host%%/*} $M effort=$R -> HTTP $code"; fail=1; }
done

first_p="$(task_profile "${TASKS%% *}")"
img="$(pv "$first_p" AGENT_IMAGE 2>/dev/null)"
prompt_files="$ROOT/prompts/agents.txt"
if [ -n "${AGENSH_TOPOLOGY_PLAN:-}" ]; then
    prompt_files=$(jq -er '.prompts[].path' "$AGENSH_TOPOLOGY_PLAN") || exit 1
fi
while IFS= read -r src; do
    want=$(sha256sum < "$src") && got=$(sudo docker run --rm --network none \
        -v "$src:/opt/omcgitea/prompts/agents.md:ro" --entrypoint sh "$img" \
        -c 'sha256sum < /opt/omcgitea/prompts/agents.md') && [ "$got" = "$want" ] \
        && log "prompt OK: $src (${want%% *})" \
        || { log "FATAL: missing, unreadable or incorrect mounted prompt: $src"; fail=1; }
done <<< "$prompt_files"

for task in $TASKS; do
    p="$(task_profile "$task")"; ef="$ENV_DIR/.env.$p"
    [ -f "$ef" ] || continue
    # Managed preparation already validated the *merged* model and its bootstrap
    # roster. compose-ready checks the sealed inputs; do not resolve it a second time.
    if [ "${PBENCH_FROZEN_COMPOSE:-0}" = 1 ]; then
        continue
    fi
    make -s compose-ready PROFILE="$p" || { fail=1; continue; }
    make -n up PROFILE="$p" >/dev/null 2>&1 || { log "FATAL: make -n up PROFILE=$p fails"; fail=1; continue; }
    read -r -a ovl <<< "${COMPOSE_OVERLAY:--f docker/docker-compose.pbench.yml}"
    if ! rendered=$(env -u ANTHROPIC_BASE_URL -u ANTHROPIC_MODEL -u ANTHROPIC_API_KEY -u AGENT_KIND \
            -u COPILOT_PROVIDER_TYPE sudo docker compose \
            -f "${PBENCH_COMPOSE_DIR:-$ROOT/docker}/_gen-prod.$p.yml" "${ovl[@]}" \
            --project-directory "$ROOT/docker" \
            --project-name "omcgitea-$p" --env-file "$ef" config 2>/dev/null); then
        log "FATAL: $p compose config FAILED to render -- tasks would exit in 60s scoring 0.00%"
        fail=1; continue
    fi
    na=$(grep -cE '^  agent-worker[0-9]+:' <<<"$rendered")
    nl=$(grep -oE 'AGENTS: .*' <<<"$rendered" | head -1 | tr ',' '\n' | grep -cE -- '-worker[0-9]+')
    if [ "$na" = "$WORKERS" ] && [ "$nl" = "$WORKERS" ]; then
        log "compose OK: $p renders $na agent services and a $nl-name AGENTS list"
    else
        log "FATAL: $p renders $na agent services / $nl AGENTS names, expected $WORKERS each"
        fail=1
    fi

done

[ "$fail" = "0" ] || { log "preflight FAILED — nothing launched"; exit 1; }
log "preflight OK: $n_tasks profiles, configured model routes, host guards, live tool calls"
if [ "${PREFLIGHT_ONLY:-0}" = "1" ]; then
    log "PREFLIGHT_ONLY=1 -- not launching"
    exit 0
fi

eta_h=$(python3 -c "print(f'{$n_tasks * float(\"$HOURS\"):.1f}')")
log "=== launching $n_tasks tasks x ${HOURS}h (~${eta_h}h), run $SUFFIX ==="
run_chain || exit $?
log "=== single-node launch $SUFFIX complete ==="
