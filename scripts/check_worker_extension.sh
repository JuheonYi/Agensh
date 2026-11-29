#!/usr/bin/env bash
# Offline only. Dependencies are installed separately; never use caller model credentials.
set -euo pipefail
cd "$(dirname "$0")/.."
scratch="$PWD/.runtime-check"
[[ -x "$scratch/node_modules/.bin/codex-acp" && -x mini-router/node_modules/.bin/tsc ]] || {
    echo 'Prepare the worktree-local test dependencies (see agent/runtimes/codex/README.md).' >&2; exit 2; }
mkdir -p "$scratch/home" "$scratch/tmp"
exec bwrap --unshare-net --unshare-pid --die-with-parent --ro-bind / / \
    --bind "$scratch" "$scratch" --bind "$scratch/tmp" /tmp --dev /dev --proc /proc --chdir "$PWD" \
    --clearenv --setenv PATH "$PATH" --setenv HOME "$scratch/home" --setenv TMPDIR /tmp \
    --setenv PYTHONPATH "$scratch/python:$PWD/tools:$PWD" --setenv PYTHONDONTWRITEBYTECODE 1 \
    --setenv PYTEST_DISABLE_PLUGIN_AUTOLOAD 1 --setenv OFFLINE_CODEX_MODULES "$scratch/node_modules" \
    -- bash -euc '
        for f in scripts/*.sh docker/worktree-helpers/* agent/runtimes/codex/{entrypoint.sh,run-codex}; do bash -n "$f"; done
        mini-router/node_modules/.bin/tsc --noEmit -p mini-router
        node --experimental-transform-types --test mini-router/test/runtime-channel.mjs
        python3 -B -m pytest -q -p no:cacheprovider --basetemp "$(mktemp -d /tmp/extension-tests.XXXXXXXX)" tools
    '
