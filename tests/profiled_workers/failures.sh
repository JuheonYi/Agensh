#!/usr/bin/env bash
# Offline destructive-failure fixtures; tests only, never operate on an existing run.
set -euo pipefail
s="$(realpath "${1:?usage: failures.sh PROVISIONED_STORAGE_ROOT}")"
w="$(cd "$(dirname "$0")" && pwd)"; src="$(cd "$w/../.." && pwd)"
t=$(mktemp -d "$s/.infra/tmp/observer-faults.XXXXXXXX")
d=(docker -H "unix://$s/.infra/runtime/docker.sock"); test "$("${d[@]}" info --format '{{.DockerRootDir}}')" = "$s/.infra/docker"; prefix="test-fault-${t##*.}";trap 'for m in missing exit timeout; do "${d[@]}" rm -f "$prefix-$m" >/dev/null 2>&1 || :; done' EXIT
one(){ local m=$1;mkdir -m 755 "$t/$m"; printf '#!/bin/sh\nprintf "ready\\n"\n' > "$t/$m/agent-profiler"; case "$m" in missing) echo 'exec sleep 100' >> "$t/$m/agent-profiler";; exit) echo 'exit 3' >> "$t/$m/agent-profiler";; timeout) printf 'echo bound\nexec sleep 110\n' >> "$t/$m/agent-profiler";; esac; chmod 555 "$t/$m/agent-profiler"; timeout 115 "${d[@]}" run --rm -i --name "$prefix-$m" --pull never --network none --read-only --cap-drop ALL --cap-add CHOWN --cap-add SETUID --cap-add SETGID --cap-add KILL --cap-add DAC_OVERRIDE --security-opt no-new-privileges --pids-limit 65 --memory=256m --tmpfs /tmp:rw,mode=1777 --tmpfs /work:rw --tmpfs /opt/data:rw --tmpfs /profiler:rw --tmpfs /opt/profiler-home:rw --mount "type=bind,src=$src/agent,dst=/opt/omcgitea,readonly" --mount "type=bind,src=$t/$m,dst=/opt/agensh-profiler,readonly" -e MODE="$m" --entrypoint python3 omcgitea-agent-pandoc:mixed-team -B - < "$w/archive_failure.py" > "$t/fault-$m.log" 2>&1; }
one missing & a=$!;one exit & b=$!;one timeout & c=$!;rc=0;for p in "$a" "$b" "$c"; do wait "$p" || rc=1; done; for m in missing exit timeout; do tail -3 "$t/fault-$m.log";done;echo "Fault receipts: $t";exit "$rc"
