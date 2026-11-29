# Team worker runtimes

`config/teams/mixed-runtimes/config.json` shows the same model on three workers: legacy Copilot, Codex via host **coproxy**, and Codex via the **OpenAI API**. A group can still be expanded with `count`. Omit `runtime` and `route` for old configs, including their Azure `endpoint` presets. For `runtime: codex` explicitly choose `route: ghc` or `route: openai`; do not combine a named route with `endpoint`. Models still use the repository's presets in `tools/llm/providers.py`. No silent fallback or interactive login. The direct route is API key auth, not ChatGPT subscription login. An OpenAI-only team needs only `AGENT_IMAGE_TAG` in the machine launch JSON and `OPENAI_API_KEY_FILE`; no GHC upstream, local proxy credentials, or running `egress-proxy` is required. Gateway selection is applied before freezing the final Compose service roster.

## What runs

Both Codex routes use the **same per-task image**, built with exact `CODEX_CLI_VERSION` and `CODEX_ACP_VERSION` Docker ARGs (defaults: 0.172.0 and 2.12.1). Override either via the build script environment or Docker `--build-arg`; `TAG` only names the image. npm records the resolved lockfile inside the image. At live preflight the launcher checks the installed versions against the image labels and records the image ID and versions in `launch.json`; offline preparation makes no Codex version claim. The existing supervisor starts the adapter as its non-root ACP child; the adapter starts the native Codex app-server. No custom agent loop. The worker renders the existing cooperation brief into `/work/AGENTS.md`, reuses the same three MCP server commands and notice shim, and translates the existing MCP exclusions to Codex's `disabled_tools`. Session data persists inside `HOME/.codex`; the existing archive format covers HOME and `/work`.

* `ghc`: Codex uses `http://egress-proxy:4180/v1`. The private machine's existing GHC egress points to the host coproxy, which must already be running. The worker fetches its `/v1/models` Codex catalog (`version: catalog`) and requires the assigned model to be present. No host `.bashrc`, `--ghc` shell wrapper, host Codex HOME, or per-worker coproxy daemon. The regular Copilot egress, including its response buffering, is unchanged.
* `openai`: Codex uses `http://openai-egress:4180/v1`. Only selected workers attach to its private internal network. The gateway forwards POST `/v1/responses` over HTTPS to `api.openai.com`, preserves streaming, and accepts only models assigned to that route. Supply the **path**, not the key, in `OPENAI_API_KEY_FILE` (absolute, regular, owner-private, readable). Only the gateway mounts it. The launch-side tool-call preflight also uses it to check authentication. Never store real credentials in the team, repository, image context or worker HOME.

The router preserves `acp_session_id:copilot` for legacy workers and scopes Codex sessions by runtime and route. On new Codex sessions it sets a deterministic worker title via `session/set_title` before the first prompt: without this the pinned adapter makes a separate model request just to name the session. Copilot receives no extra ACP request. Explicit-runtime snapshots use v2; legacy-only inputs still emit v1. `python3 -B tools/team_config.py inspect FILE` reads either version without modifying it. The separate `../analysis` checkout is **not** changed here; its v1-only reader does not consume new v2 snapshots.

## Checkout selection, images, and boundaries

The launcher's source directory is independent of the sibling `ProgramBench` path. `docker/worktree-helpers/{workspace-env,in-env}` are **uninstalled copies** for the local installation. They honor `AGENSH_SOURCE_ROOT` and fall back to `$AGENSH_CODE_ROOT/Agensh` only when it is unset. `prepare_launch.py` passes the actual checkout and checks the physical cwd reported by the host helper and (on real launch) the namespace helper. An older helper that silently switches to the original checkout is rejected. No automatic changes are made to external `.infra` files. Use `--helper-dir "$PWD/docker/worktree-helpers"` to select this trusted pair without changing the installation. Omit the option for the original `$STORAGE/.infra/bin` behavior: offline preparation requires only `workspace-env`; a real launch or explicit `--helper-dir` requires both executables. Storage and source paths remain independent of helper selection.

For a future, explicitly approved build in the intended private Docker engine: `TAG=<machine-agent-tag> scripts/build_codex_worker.sh <task-id>` builds `omcgitea-agent-<short>:<machine-agent-tag>-codex`. Mixed teams also need the router built from this checkout, default `omcgitea-mini-router:agent-extension` (override via `MINI_ROUTER_IMAGE`). The original task image remains the Actions runner/legacy worker; do not overwrite its tag. Build is separate from launch. `--prepare-only` renders without an engine or inference, but still writes a private launch under the specified storage root: use a local test fixture, **not** production storage, for a worktree-only check.

For another runtime, register its image suffix, native session activity directory, supported routes, binary/entrypoint checks and optional capabilities in `tools/worker_runtimes.py`; add its worker image/entrypoint (or adapter if it does not speak ACP). Route changes do not require a separate worker image. Single-agent Compose and profiling are out of scope. This worktree was based on `f9749b5`; the separate `my-work` profiling changes are not part of this verification.

## Offline verification on Linux

The entrypoint below requires `bwrap`, a Docker **Compose CLI** (rendering only), Bash, Python 3.11+ and Node 22.23.3. To prepare test dependencies in the worktree without using a host package cache:

```bash
mkdir -p .runtime-check/{home,tmp}
export HOME="$PWD/.runtime-check/home" TMPDIR="$PWD/.runtime-check/tmp"
export PIP_CACHE_DIR="$PWD/.runtime-check/pip-cache" npm_config_cache="$PWD/.runtime-check/npm"
python3 -B -m pip --disable-pip-version-check install --no-compile --target .runtime-check/python pytest PyYAML -r tools/llm/requirements.txt
cli=$(sed -n 's/^ARG CODEX_CLI_VERSION=//p' agent/runtimes/codex/Dockerfile)
acp=$(sed -n 's/^ARG CODEX_ACP_VERSION=//p' agent/runtimes/codex/Dockerfile)
npm install --prefix .runtime-check --save-exact --ignore-scripts --no-audit --no-fund "@openai/codex@$cli" "@agentclientprotocol/codex-acp@$acp"
npm ci --prefix mini-router --ignore-scripts --no-audit --no-fund
./scripts/check_worker_extension.sh
```

The check mounts the filesystem read-only except `.runtime-check`, binds its tmp directory as `/tmp`, and uses an isolated network/PID namespace. It exercises the pinned Codex binary and adapter with **loopback-only** model/MCP fixtures through both egress implementations, tests publication/denial of tools, two turns, session restore, cancellation, model selection, activity files and archive validation. The router's Unix-socket lifecycle and source-selection helpers are also tested separately. It does **not** build images, use an external credential, call a real model, or run a ProgramBench task. Real container shutdown, real team services, engine namespace mounts and live upstream behavior require a separate deployment test.
