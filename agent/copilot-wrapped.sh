#!/bin/bash
set -eu
# Keep the Agensh ACP invocation stable. Only translate its remote-off request
# for an image whose exact CLI passed the non-steerable ACP build probe.
args=("$@")
for opt in "$@"; do
    [[ "$opt" == --acp ]] || continue
    case "$(< /opt/copilot-cli/acp-remote-policy)" in
        explicit-flag) ;;
        verified-default-off)
            args=()
            for arg in "$@"; do
                [[ "$arg" != --remote ]] || { echo "Remote steering is not allowed on an Agensh worker" >&2; exit 2; }
                [[ "$arg" == --no-remote ]] || args+=("$arg")
            done ;;
        *) echo "Missing or unverified worker ACP policy" >&2; exit 2 ;;
    esac
    break
done
exec /opt/agentrt/bin/node /opt/copilot-cli/node_modules/.bin/copilot "${args[@]}"
