#!/usr/bin/env bash
# Sequence inference, verified trajectory copies, profile cleanup and evaluation.
# PHASE separates run/eval so the launcher can overlap evaluation with later tasks.

set -u
PROFILE="${PROFILE:?PROFILE=pbench-<mode>-<task> required}"
: "${TASKS_ENV:?TASKS_ENV (comma-separated task ids) required}"
: "${SUFFIX:?SUFFIX (<mode>.<RUN_ID>) required}"
: "${TRAJ_ROOT:?TRAJ_ROOT required}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PBENCH_OUTPUT_DIR="${PBENCH_OUTPUT_DIR:-$ROOT/out}"
LOG="${LOG:-$PBENCH_OUTPUT_DIR/chain-${PROFILE}.log}"
SUMMARY="${SUMMARY:-$PBENCH_OUTPUT_DIR/chain-${PROFILE}.summary}"
OUT_ROOT="${OUT_ROOT:-$PBENCH_OUTPUT_DIR/$PROFILE}"
PB_REPO="${PROGRAMBENCH_REPO:-$HOME/programbench}"
DOCKER_SUDO_SHIM="$ROOT/scripts/pbench-docker-sudo.sh"
ENV_FILE="${ENV_DIR:-$ROOT}/.env.$PROFILE"
if [ -z "${DATA_ROOT:-}" ] && [ -f "$ENV_FILE" ]; then
    DATA_ROOT="$(awk -F= '$1=="DATA_ROOT"{sub(/\r$/,"",$2); print $2; exit}' "$ENV_FILE")"
fi
DATA_ROOT="${DATA_ROOT:-$ROOT/.claude-team-data}"
DATA_DIR="$DATA_ROOT/$PROFILE"

mkdir -p "$TRAJ_ROOT" "$PBENCH_OUTPUT_DIR"
touch "$SUMMARY"

log() { echo "[chain $(date -u +%H:%M:%S)] $*" | tee -a "$LOG"; }

port_is_free() {
    python3 - "$1" <<'PY' >/dev/null 2>&1
import socket, sys
s = socket.socket()
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
try:
    s.bind(("0.0.0.0", int(sys.argv[1])))
except OSError:
    sys.exit(1)
finally:
    s.close()
PY
}

pick_free_port() {
    python3 - <<'PY'
import socket
s = socket.socket()
s.bind(("0.0.0.0", 0))
print(s.getsockname()[1])
s.close()
PY
}

ENV_BACKUP=""
restore_env() {
    if [ -n "$ENV_BACKUP" ] && [ -f "$ENV_BACKUP" ]; then
        sudo mv "$ENV_BACKUP" "$ENV_FILE" \
            && log "restored $ENV_FILE from $ENV_BACKUP" \
            || log "WARN: failed to restore $ENV_FILE from $ENV_BACKUP"
        ENV_BACKUP=""
    fi
}

allocate_ports() {
    # Temporarily rewrite occupied profile ports and restore the original file on exit.
    if [ ! -f "$ENV_FILE" ]; then
        log "FATAL: $ENV_FILE missing — cannot resolve ports for profile $PROFILE"
        return 1
    fi
    local orig_http orig_mm
    orig_http=$(sudo grep -E '^EDGE_HTTP_PORT=' "$ENV_FILE" | cut -d= -f2- | tr -d '\r')
    orig_mm=$(  sudo grep -E '^EDGE_MM_PORT='   "$ENV_FILE" | cut -d= -f2- | tr -d '\r')
    EDGE_HTTP_PORT="$orig_http"
    EDGE_MM_PORT="$orig_mm"
    local changed=0
    if [ -z "$EDGE_HTTP_PORT" ] || ! port_is_free "$EDGE_HTTP_PORT"; then
        local new; new=$(pick_free_port)
        log "EDGE_HTTP_PORT ${EDGE_HTTP_PORT:-unset} unavailable → reallocating to $new"
        EDGE_HTTP_PORT="$new"; changed=1
    fi
    if [ -z "$EDGE_MM_PORT" ] || [ "$EDGE_MM_PORT" = "$EDGE_HTTP_PORT" ] || ! port_is_free "$EDGE_MM_PORT"; then
        local new; new=$(pick_free_port)
        while [ "$new" = "$EDGE_HTTP_PORT" ]; do new=$(pick_free_port); done
        log "EDGE_MM_PORT ${EDGE_MM_PORT:-unset} unavailable → reallocating to $new"
        EDGE_MM_PORT="$new"; changed=1
    fi
    if [ $changed -eq 1 ] && [ "${PBENCH_FROZEN_COMPOSE:-0}" = 1 ]; then
        log "FATAL: reserved ports are occupied; refusing to rewrite a frozen launch profile"
        return 1
    fi
    if [ $changed -eq 1 ]; then
        ENV_BACKUP="$ENV_FILE.chain-orig"
        if [ -f "$ENV_BACKUP" ]; then
            log "WARN: $ENV_BACKUP already exists (leftover from crashed prior chain); restoring it before re-backing-up"
            sudo mv "$ENV_BACKUP" "$ENV_FILE" \
                || { log "FATAL: cannot restore stale $ENV_BACKUP"; return 1; }
        fi
        sudo cp -a "$ENV_FILE" "$ENV_BACKUP" || { log "FATAL: cannot back up $ENV_FILE"; return 1; }
        sudo sed -i -E "s|^EDGE_HTTP_PORT=.*|EDGE_HTTP_PORT=$EDGE_HTTP_PORT|" "$ENV_FILE"
        sudo sed -i -E "s|^EDGE_MM_PORT=.*|EDGE_MM_PORT=$EDGE_MM_PORT|"       "$ENV_FILE"
        trap 'restore_env' EXIT
        log "rewrote $ENV_FILE: EDGE_HTTP_PORT=$EDGE_HTTP_PORT EDGE_MM_PORT=$EDGE_MM_PORT (orig at $ENV_BACKUP)"
    else
        log "ports free: EDGE_HTTP_PORT=$EDGE_HTTP_PORT EDGE_MM_PORT=$EDGE_MM_PORT"
    fi
    export EDGE_HTTP_PORT EDGE_MM_PORT
}

wait_for_docker() {
    local i=0
    while ! sudo docker info >/dev/null 2>&1; do
        i=$((i+1))
        if [ $i -gt 60 ]; then
            log "FATAL: docker daemon did not become ready in 5 min"
            return 1
        fi
        sleep 5
    done
    log "docker daemon ready"
}

publish_rc() {
    local tmp
    tmp=$(mktemp -- "$1.tmp.XXXXXXXX") || return 1
    if printf '%s\n' "$2" > "$tmp" && mv -fT -- "$tmp" "$1"; then return 0; fi
    rm -f -- "$tmp"
    return 1
}

# The live receipt and its archived copy refer to this exact task/SUFFIX.
# Neither an archive filename nor profiler coverage is a runner exit status.
run_rc() {
    local file value rc=''
    for file in "$PBENCH_OUTPUT_DIR/pbench-$1-$SUFFIX.rc" "$TRAJ_ROOT/$1.$SUFFIX/run.rc"; do
        [[ -e $file || -L $file ]] || continue
        [[ -f $file && ! -L $file ]] && IFS= read -r value < "$file" || return 1
        [[ $value =~ ^(0|[1-9][0-9]{0,2})$ && $value -le 255 ]] || return 1
        cmp -s -- "$file" <(printf '%s\n' "$value") || return 1
        [[ -z $rc || $rc == "$value" ]] || return 1
        rc=$value
    done
    [[ -n $rc ]] && printf '%s\n' "$rc"
}

prior_attempt() {
    local path
    for path in "$OUT_ROOT/$1" "$OUT_ROOT/$1.$SUFFIX.archived" "$TRAJ_ROOT/$1.$SUFFIX/"{out,data-root,run.rc} \
                "$PBENCH_OUTPUT_DIR/pbench-$1-$SUFFIX."{log,rc}; do
        [[ ! -e $path && ! -L $path ]] || return 0
    done
    return 1
}

require_successful_output() {
    local task=$1 dir=$2 dst="$TRAJ_ROOT/$1.$SUFFIX" rc marker
    rc=$(run_rc "$task") || { log "REFUSE $task: missing, invalid or conflicting runner rc"; return 1; }
    [[ $rc == 0 ]] || { log "REFUSE $task: runner exited $rc"; return "$rc"; }
    for marker in RUN_FAILED EXPORT_FAILED; do
        if [[ -e $dir/$marker || -L $dir/$marker || -e $dst/out/$marker || -L $dst/out/$marker ]]; then
            log "REFUSE $task: $marker"; return 1
        fi
    done
    # The exporter guarantees a root compile.sh. An empty fallback tar is not a submission.
    if [[ ! -f $dir/submission.tar.gz ]] ||
       ! (set -o pipefail; tar -tzf "$dir/submission.tar.gz" | grep -Ex '(\./)?compile\.sh' >/dev/null); then
        log "REFUSE $task: missing or invalid submission"; return 1
    fi
}

require_evaluable() {
    local task=$1 dir=$2 dst="$TRAJ_ROOT/$1.$SUFFIX"
    if [[ -d $OUT_ROOT/$task && -d $OUT_ROOT/$task.$SUFFIX.archived ]]; then
        log "REFUSE $task: conflicting working and archived outputs"; return 1
    fi
    require_successful_output "$task" "$dir" || return $?
    [[ -f $dst/out/submission.tar.gz ]] && cmp -s -- "$dir/submission.tar.gz" "$dst/out/submission.tar.gz" || {
        log "REFUSE $task: submission differs from its snapshot"; return 1;
    }
    verify_snapshot "$dst" || { log "REFUSE $task: incomplete worker archives"; return 1; }
}

# archive.check verifies each present worker, not whether a worker directory
# disappeared. Compare the roster as well, using the original team or profile.
verify_snapshot() {
    python3 -B - "$ROOT" "$1" "$ENV_FILE" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from agent.archive import check
from tools.team_config import archived

dst, profile = map(Path, sys.argv[2:])
data = dst / "data-root"
try:
    workers = {p.name for p in (data / "agents").iterdir() if p.is_dir()}
    if archived(dst, workers) is None:
        env = dict(line.split("=", 1) for line in profile.read_text().splitlines() if "=" in line)
        expected = {f"{env['ORG_NAME']}-worker{i+1}" for i in range(int(env['PBENCH_WORKERS_PER_TEAM']))}
        if not workers or workers != expected:
            raise ValueError("worker roster does not match the run profile")
    failures = check(data)
    if failures:
        raise ValueError("; ".join(failures))
except (OSError, ValueError, KeyError) as error:
    sys.exit(f"Invalid snapshot {dst}: {error}")
PY
}

salvage_interrupted() {
    [[ -d $DATA_DIR ]] || return 0
    local t dir current='' dst matched=0
    for dir in "$OUT_ROOT"/*/; do
        [[ -d $dir ]] || continue
        t=${dir%/}; t=${t##*/}
        case "$t" in *.archived|*.aborted|*.interrupted) continue;; esac
        [[ -z $current ]] || { log "REFUSE ambiguous live state; preserving $DATA_DIR"; return 1; }
        current=$t
    done
    for t in "${TASKS[@]}"; do
        [[ $t != "$current" ]] || matched=1
    done
    (( matched )) || { log "REFUSE unattributed live state; preserving $DATA_DIR"; return 1; }
    dst="$TRAJ_ROOT/$current.$SUFFIX"
    # The resume loop validates existing snapshots; never overwrite one here.
    [[ ! -e $dst/data-root && ! -e $dst/out && ! -e $dst/run.rc ]] || return 0
    require_successful_output "$current" "$OUT_ROOT/$current" || return $?
    snapshot_run_and_clean "$current"
}

snapshot_run_and_clean() {
    # Preserve both service data and task output, then verify source and copied archives.
    local task="$1" rc
    local dst="$TRAJ_ROOT/${task}.${SUFFIX}"
    rc=$(run_rc "$task") || { log "REFUSE snapshot/cleanup for $task: unknown run outcome"; return 1; }
    log "snapshotting $task -> $dst"
    sudo mkdir -p "$dst" || return 1
    if [ -d "$DATA_DIR" ]; then
        sudo cp -a "$DATA_DIR/." "$dst/data-root/" \
            && log "copied DATA_ROOT -> $dst/data-root/" \
            || { log "ERROR: DATA_ROOT copy failed; refusing cleanup"; return 1; }
    else
        log "WARN: $DATA_DIR missing, nothing to snapshot from data-root"
    fi
    if [ -d "$OUT_ROOT/$task" ]; then
        sudo mkdir -p "$dst/out" || return 1
        sudo rsync -aHAX --exclude='/bin/executable' -- "$OUT_ROOT/$task/" "$dst/out/" \
            && log "copied out/$task -> $dst/out/" \
            || { log "ERROR: out/$task copy failed; refusing cleanup"; return 1; }
    fi
    # A previous snapshot may already hard-link this root-owned reference.
    # Never chown its inode (the cache and other runs share it).
    sudo find "$dst" -path "$dst/out/bin/executable" -prune -o \
        -exec chown -h "$(id -u):$(id -g)" {} + || return 1
    if [ -f "$OUT_ROOT/$task/bin/executable" ]; then
        python3 "$ROOT/tools/seed_cache.py" share "$OUT_ROOT/$task/bin/executable" \
            "$dst/out/bin/executable" || return 1
    fi
    # This records only the runner exit, even when export/archive validation fails.
    publish_rc "$dst/run.rc" "$rc" || return 1
    sudo -n python3 "$ROOT/agent/archive.py" check "$DATA_DIR" || return 1
    if [[ $rc == 0 ]]; then
        require_evaluable "$task" "$OUT_ROOT/$task" || return $?
    else
        python3 "$ROOT/agent/archive.py" check "$dst/data-root" || return 1
    fi
    log "make clean PROFILE=$PROFILE (out/$task preserved for Phase 2 eval)"
    (cd "$ROOT" && make clean PROFILE="$PROFILE") >>"$LOG" 2>&1 \
        || log "WARN: make clean returned non-zero"
}

eval_and_archive() {
    local task="$1"
    local task_out="$OUT_ROOT/$task"
    local dst="$TRAJ_ROOT/${task}.${SUFFIX}"
    require_evaluable "$task" "$task_out" || return $?
    log "eval: $task"
    local pbench_tmp="$task_out/_evaltmp"
    rm -rf "$pbench_tmp"; mkdir -p "$pbench_tmp"
    if command -v uv >/dev/null 2>&1; then
        ( cd "$PB_REPO" && \
          PROGRAMBENCH_DOCKER_EXECUTABLE="$DOCKER_SUDO_SHIM" \
          TMPDIR="$pbench_tmp" \
          PATH="$HOME/.local/bin:$PATH" \
          uv run programbench eval "$OUT_ROOT" --filter "$task" --image-tag task_cleanroom_v6 ) >>"$LOG" 2>&1 \
            || { local rc=$?; log "ERROR: eval $task exited $rc; preserving output"; return "$rc"; }
    else
        log "FATAL eval $task: uv not on PATH"
        return 1
    fi
    local eval_json="$task_out/$task.eval.json"
    [[ -s $eval_json ]] || { log "ERROR: evaluator produced no result for $task"; return 1; }
    report_score "$task" || return 1
    sudo cp -a "$eval_json" "$dst/out/" && sudo chown "$(id -u):$(id -g)" "$dst/out/$task.eval.json" || return 1
    sudo mv -T "$task_out" "${task_out}.${SUFFIX}.archived"
}

report_score() {
    # This diagnostic counts raw attempt rows; use tools/pbench_score_report.py
    # for the official canonical-kept score when comparing experiments.
    (set -o pipefail; python3 - "$OUT_ROOT/$1/$1.eval.json" "$1" <<'PY' | tee -a "$LOG" "$SUMMARY"
import json,sys,collections
p=sys.argv[1]; task=sys.argv[2]
d=json.load(open(p))
tr=d.get("test_results",[])
c=collections.Counter(t.get("status","unknown") for t in tr)
passed=c.get("passed",0); total=len(tr)
pct=(100*passed/total) if total else 0
print(f"SCORE {task}: {pct:.2f}% ({passed}/{total}) breakdown={dict(c)}")
PY
    )
}

launch_task() {
    # Keep inference alive across terminal disconnects and record its exit separately.
    local task="$1"
    local hours="${HOURS:-6}"
    local team
    team="$(awk -F= '$1=="AGENT_TEAM_SNAPSHOT"{print substr($0,length($1)+2);exit}' "$ENV_FILE")"
    if [ -n "$team" ]; then
        python3 - "$ROOT" "$team" "$TRAJ_ROOT/${task}.${SUFFIX}/team_config.json" <<'PY' || return 1
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]) / "tools"))
from team_config import read_snapshot, write_snapshot
write_snapshot(read_snapshot(sys.argv[2]), Path(sys.argv[3]))
PY
    fi
    log "launching $task (${hours}h, SKIP_EVAL=1)"
    cd "$ROOT" || { log "FATAL: cd $ROOT failed"; return 1; }
    local run_log="$PBENCH_OUTPUT_DIR/pbench-${task}-${SUFFIX}.log"
    local rcfile="$PBENCH_OUTPUT_DIR/pbench-${task}-${SUFFIX}.rc"
    { nohup env \
        TASK="$task" \
        HOURS="$hours" \
        PROFILE="$PROFILE" \
        OUT_DIR="$OUT_ROOT" \
        PROGRAMBENCH_REPO="$PB_REPO" \
        PATH="$HOME/.local/bin:$PATH" \
        SKIP_EVAL=1 \
        "$ROOT/scripts/pbench_run.sh" \
        >> "$run_log" 2>&1
      publish_rc "$rcfile" "$?"
    } &
    local pid=$!
    disown
    log "launched $task pid=$pid"
    while kill -0 "$pid" 2>/dev/null; do sleep 60; done
    local rc; rc=$(run_rc "$task") || rc=unknown
    log "$task pid=$pid exited rc=$rc"
    if [ "$rc" != "0" ]; then
        mkdir -p "$OUT_ROOT/$task" 2>/dev/null || true
        echo "run failed rc=$rc at $(date -u +%FT%TZ); see out/pbench-${task}-${SUFFIX}.log" \
            > "$OUT_ROOT/$task/RUN_FAILED" 2>/dev/null || true
        log "WARN: $task RUN FAILED (rc=$rc) — marked RUN_FAILED; any eval of it is meaningless"
        [[ $rc =~ ^[1-9][0-9]*$ && $rc -le 255 ]] && return "$rc"
        return 1
    fi
    return 0
}

IFS=',' read -r -a TASKS <<< "$TASKS_ENV"

log "=== chain start (${#TASKS[@]} tasks x ${HOURS:-6}h; profile=$PROFILE; suffix=$SUFFIX; traj=$TRAJ_ROOT) ==="

PHASE="${PHASE:-both}"

wait_for_docker || exit 1
if [ "$PHASE" != "eval" ]; then
    allocate_ports || exit 1
    salvage_interrupted || exit $?
fi

if [ "$PHASE" = "both" ] || [ "$PHASE" = "run" ]; then
log "=== Phase 1: RUN (SKIP_EVAL=1) ==="
for t in "${TASKS[@]}"; do
    archived="$OUT_ROOT/$t.$SUFFIX.archived"
    if prior_attempt "$t"; then
        dir="$OUT_ROOT/$t"; [[ ! -d $archived ]] || dir=$archived
        require_evaluable "$t" "$dir" || exit $?
        log "skipping inference for $t (verified existing run)"
        continue
    fi
    [[ ! -e $DATA_DIR ]] || { log "REFUSE new inference over existing $DATA_DIR"; exit 1; }
    # Claim even the interval before the runner creates its output directory.
    (set -C; : > "$PBENCH_OUTPUT_DIR/pbench-$t-$SUFFIX.log") || {
        log "REFUSE duplicate inference for $t"; exit 1;
    }
    rc=0
    launch_task "$t" || rc=$?
    snapshot_run_and_clean "$t" || exit $?
    [ "$rc" -eq 0 ] || exit "$rc"
done
log "=== Phase 1 complete ==="
fi

if [ "$PHASE" = "both" ] || [ "$PHASE" = "eval" ]; then
log "=== Phase 2: EVAL ==="
for t in "${TASKS[@]}"; do
    archived="$OUT_ROOT/$t.$SUFFIX.archived"
    if [[ -d $archived ]]; then
        require_evaluable "$t" "$archived" || exit $?
        [[ -s $archived/$t.eval.json ]] && cmp -s -- "$archived/$t.eval.json" "$TRAJ_ROOT/$t.$SUFFIX/out/$t.eval.json" || {
            log "REFUSE $t: missing or inconsistent archived evaluation"; exit 1;
        }
        log "eval-skip $t (verified existing evaluation)"
        continue
    fi
    eval_and_archive "$t" || exit $?
done
log "=== Phase 2 complete ==="
fi

if [ "$PHASE" = "eval" ] || [ "$PHASE" = "both" ]; then
    log "=== chain complete ==="
    log "summary written to $SUMMARY:"
    cat "$SUMMARY" | tee -a "$LOG"
else
    log "=== run phase complete (eval detached; summary follows from it) ==="
fi
