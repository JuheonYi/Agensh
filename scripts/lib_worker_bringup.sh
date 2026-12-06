# Run independent worker activations. Sourcing this file does not launch jobs
# or install traps. The callback receives the 1-based worker index.
bringup_clock_cs() {
    local clock
    read -r clock _ < /proc/uptime
    printf -v "$1" '%d' "$((10#${clock%.*} * 100 + 10#${clock#*.}))"
}

bringup_run() {
    local count=$1 interval=$2 limit=$3 timeout=$4 callback=$5
    shift 5
    [[ $count =~ ^[1-9][0-9]*$ && $interval =~ ^(0|[1-9][0-9]*)$ &&
       $limit =~ ^[1-9][0-9]*$ && $timeout =~ ^[1-9][0-9]*$ ]] || {
        log "invalid bring-up count, interval, concurrency or timeout"; return 1;
    }
    local -A jobs=() deadlines=() stopping=()
    local wi=1 failed=0 received=0 interrupted=0 pid next=0 now submitted delay
    local saved monitor=0
    saved=$(trap -p INT TERM HUP)
    [[ $- != *m* ]] || monitor=1
    # Defer cancellation until the just-forked PID is registered. Only launch
    # jobs are process-group leaders; never reap the watchdog or other runs.
    trap 'interrupted=130' INT
    trap 'interrupted=143' TERM
    trap 'interrupted=129' HUP
    while (( (!interrupted && wi <= count) || ${#jobs[@]} )); do
        bringup_clock_cs now
        for pid in "${!jobs[@]}"; do
            if [[ ${stopping[$pid]+yes} ]]; then
                # The leader can exit on TERM while a descendant is still alive.
                if kill -0 -- "-$pid" 2>/dev/null; then
                    (( now >= deadlines[$pid] )) || continue
                    kill -KILL -- "-$pid" 2>/dev/null || :
                    kill -0 "$pid" 2>/dev/null && continue
                fi
                wait "$pid" 2>/dev/null || :
            elif (( !interrupted )) && ! kill -0 "$pid" 2>/dev/null; then
                if wait "$pid"; then received=$((received+1))
                else log "worker ${jobs[$pid]} activation failed"; failed=$((failed+1)); fi
            elif (( interrupted || now >= deadlines[$pid] )); then
                if (( !interrupted )); then
                    log "worker ${jobs[$pid]} activation timed out (${timeout}s)"
                    failed=$((failed+1))
                fi
                kill -TERM -- "-$pid" 2>/dev/null || :
                stopping[$pid]=1
                deadlines[$pid]=$((now+200))  # TERM grace, still occupying its slot
                continue
            else
                continue
            fi
            unset 'jobs[$pid]' 'deadlines[$pid]' 'stopping[$pid]'
        done
        bringup_clock_cs now
        if (( ! interrupted && wi <= count && now >= next && ${#jobs[@]} < limit )); then
            log "submitting worker $wi/$count"
            set -m
            (set +m; "$callback" "$wi" "$@") &
            pid=$!
            bringup_clock_cs submitted
            (( monitor )) || set +m
            jobs[$pid]=$wi
            deadlines[$pid]=$((submitted+100*timeout))
            wi=$((wi+1))
            # Pace actual submissions. Never burst to catch up after saturation.
            next=$((submitted+100*interval))
            continue
        fi
        (( (!interrupted && wi <= count) || ${#jobs[@]} )) || break
        # Wake for the next slot, or to collect finished jobs and enforce deadlines.
        delay=$((next-now))
        if (( delay > 0 && delay < 20 )); then
            printf -v delay '0.%02d' "$delay"
        else
            delay=0.2
        fi
        sleep "$delay" || :
    done
    trap - INT TERM HUP
    eval "$saved"
    log "kickoff receipts: $received/$count"
    if (( interrupted )); then return "$interrupted"; fi
    (( failed == 0 && received == count ))
}
