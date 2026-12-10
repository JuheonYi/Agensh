# Reproducing Agensh experiments

This guide covers the released single-node team and standalone single-agent
baseline. Both use native Copilot ACP sessions and ProgramBench's v6 cleanroom.
A **team** is a group of collaborating **agents**; **worker** refers to an
individual agent's runtime. A **peer** is another agent in the same team.
Run commands from the repository root, and record the release revision,
evaluator revision, image digests and configuration for each experiment.

The defaults are 8 workers, 6 hours per task, `gpt-5.6-sol`, high reasoning
effort, the Responses API and a 272,000-token prompt window. The launch scripts
check the recorded model settings before starting.

For a configured team, pass `--team-config PATH` with the JSON described in
[Mixed-model teams](tools/README.md#mixed-model-teams). The launcher passes the
resolved path as `AGENT_CONFIG` to the existing low-level scripts. The definition
sets the team size and worker assignments; the low-level homogeneous defaults
are unchanged.

## Repository layout

| Component | Guide |
|---|---|
| Worker image, Copilot and shutdown archives | [agent/](agent/README.md) |
| Shared context and work claims | [board-service/](board-service/README.md) |
| Event routing and messaging | [mini-router/](mini-router/README.md) |
| Bootstrap-issued worker tokens | [secret-service/](secret-service/README.md) |
| Compose, provisioning and host guards | [docker/](docker/README.md) |
| Runtime instructions and launch messages | [prompts/](prompts/README.md) |
| Launch and lifecycle scripts | [scripts/](scripts/README.md) |
| Compose generation, submission export and scoring | [tools/](tools/README.md) |

The [technical report](agensh.pdf) describes the cooperation loop. Prompts,
configuration, ACP code and MCP adapters are mounted from the checkout;
keep that checkout fixed throughout a run.

## Prerequisites

### Local isolated installation

The source checkouts and analysis live under `~/agensh`. Pass a provisioned
experiments disk with `--storage-root`; this installation uses
`/data2/juheon/Agensh`. The launcher derives the code root from its own file.
The storage root is not inferred from the source or the working directory.
Task preparation, launch, archiving and evaluation use this repository's scripts.

| Directory | Contents |
|---|---|
| `Agensh/`, `ProgramBench/` | Source checkouts under `~/agensh` |
| `Agensh/config/teams/` | Reusable team JSON files; related definitions can share a directory |
| `$STORAGE/.infra/config/` | Machine-specific Docker, systemd, networking and model-route settings |
| `$STORAGE/.infra/launches/<run-id>/` | Private generated task profiles, Compose, team snapshots and nonsecret launch summary |
| `$STORAGE/datasets/<task-id>/` | Local test blobs and licenses for all five prepared tasks |
| `$STORAGE/runs/` | `output/` for submissions and scoring, `trajectories/` by default for archives |
| `analysis/` | Post-run extraction, checkpoint evaluation, plots and replay code; see [analysis guide](../analysis/README.md) |
| `analysis/reports/` | Derived analysis metrics, graphs and standalone replay HTML |
| `$STORAGE/.infra/` | Private Docker/containerd storage, sockets, HOME directories, live `state/`, caches, `venvs/programbench/` and tools |

Dataset files are hard links to the retained download cache, not symlinks.
`PROGRAMBENCH_BLOB_DIR` points at `datasets/`; no ProgramBench code change is needed.
Archived runs retain their original provenance; old paths in historical logs are
not rewritten.

**Normal workflow on this installation**:

```bash
cd ~/agensh/Agensh
STORAGE=/data2/juheon/Agensh
TEAM_CONFIG=config/teams/budget-matched/sol-16-copilot.json
./scripts/launch_single_node.sh --storage-root "$STORAGE" --team-config "$TEAM_CONFIG" --task jgm__pandoc.5caad90 --minutes 90 --prepare-only
# Start a fresh launch using the same inputs:
./scripts/launch_single_node.sh --storage-root "$STORAGE" --team-config "$TEAM_CONFIG" --task jgm__pandoc.5caad90 --minutes 90
```

Pass exactly one JSON file per launch. Relative paths start at the caller's
working directory; directories are not searched. For an older preset, replace
`--team sol1-luna15` with `--team-config config/teams/sol1-luna15/config.json`.
Moving an unchanged definition does not change its resolved workers or hash.
`--topology self-organized` (the default) uses the original peer prompt unchanged.
`--topology centralized` designates worker1 as coordinator and the remaining workers
as assignees (minimum two agents); only the role sentences differ. Tools, merge
permissions and all runner messages stay the same. `topology.json` records roles
and prompt hashes alongside the launch and trajectory. The 1+15 comparison team
is `config/teams/sol61-1-luna6-15/config.json`.
The task trajectory still archives `team_config.json` with the parsed input
under `input` and the expanded worker assignments under `workers`.

Optionally pass `--trajectory-dir PATH` to either command. Unlike `--team-config`,
a relative destination is under `$STORAGE/runs/`: for example,
`--trajectory-dir trajectories/budget-matched` saves to
`$STORAGE/runs/trajectories/budget-matched/<task>.single-node.<run-id>/`.
An absolute path selects a directory directly (it must be accessible to the
launcher and private engine). If omitted, the usual `TRAJ_ROOT` is unchanged.
The config location does not select the destination. Run IDs, `runs/output/`,
datasets and existing archives are unchanged. `--prepare-only` records the
planned destination but does not create the trajectory.

The selected disk must already contain its datasets and `.infra/` machine setup.
A real launch verifies that the private daemon belongs to that disk. Changing
this option does not install or reconfigure a system service.

Repeat `--task` to select several tasks. Each invocation issues a new run ID
and private Compose profile suffix; no previously prepared directory is
overwritten. `--prepare-only` renders and validates the merged Compose model
offline (including worker model/image mapping and disjoint task networks).
It does not enter the engine namespace, start containers, call models or
evaluate. Its network slot is a preview, not a permanent reservation.
A real launch leases a slot through completion, checks installed images,
ports and networks in the isolated engine and invokes the existing preflight
and launcher. It never installs/restarts the host engine. Existing
`PREFLIGHT_ONLY=1` on `scripts/launch_single_node.sh` is **not** an offline
check; that preflight probes containers and model endpoints.

**What is reused:** task worker images and cleanroom images are local prerequisites;
ordinary `up` uses `--no-build --pull never`, even when starting a single worker.
Pull third-party images or explicitly build project images before running. Local
shared service build inputs are checked for changes at preflight. A changed team
does not require a new worker image.

Each team launch freezes a generated base per task and one copy of each overlay
in its private `generated/` directory. Preparation validates the merged model
once and stores its service roster. Worker startup, status and teardown verify
the recorded checksums and use those same files; missing or edited inputs are
an error, not a reason to regenerate them. Docker still interpolates the actual
run-start clock and reference-file bind when starting services. A new independent
launch gets its own passwords, ports, team snapshot, workspaces and mutable data.

On first use of a resolved cleanroom image ID, the team runner extracts its
official `/workspace` into `$STORAGE/.infra/cache/task-seeds/`. The cache key
includes the seed extractor source version. Concurrent runs lock per key and
publish only complete entries. Each run gets an independent `_seed/` working
copy. The root-owned, execute-only reference binary is **hard-linked** into
both `out/bin/executable` and the archived output on the same filesystem;
a different filesystem receives a protected copy instead. Workers still mount
only the individual binary read-only. Existing archives are never rewritten.
`--prepare-only` does not populate this cache or contact Docker's daemon.

**Optional per-worker recording:** add `--profile` to the same launcher command.
Provision the profiler-owned Linux worker bundle at `$STORAGE/.infra/tools/worker-profiler/`
(see `tools/worker_bundle/README.md` in the agent-profiler checkout). Its versioned manifest
and SHA-256s, not its CLI help text, define the deployment contract. `--profile
--prepare-only` validates the assets and Compose without starting observers or agents.
Without `--profile` no profiler, helper or observer manager is required. `--profile` supports Copilot, Codex, and mixed teams. All profiled teams require the current v4 worker-profiler bundle.

The bridge still starts the selected worker process and forwards ACP. It supplies
only the PID, per-worker name and common data store to `attach`. `ready` is not a
recording: the first successful prompt must be followed by verified `bound` status.
Setup/hook errors, early observer exit and finalization timeout mark **observation**
incomplete; they do not prevent saving the native HOME and `/work` archive or
running the normal evaluator. The independent measurement receipt is `profiler.json`
next to each boot manifest; `profiling-status.json` in the trajectory records the
experiment exit code and measurement outcome. `recording_complete` is the worker's
finalization receipt; `recording_verified` verifies the named sessions/segments against
their raw DB and current analysis DB. Neither implies complete I/O. `complete` also
requires per-segment CPU/RSS/disk/network coverage. The per-metric `gaps` are Unix-time
intervals; zero-valued counters count as observed. Gaps include missing worker frames,
missing measurements on observed children, and sampling stalls; short-lived processes
never observed by the sampler cannot be certified. Reconnects may create multiple segments.
Coverage is checked **after** ordinary evaluation; it does not change benchmark scores.
An incomplete requested measurement
is reported as a launch failure after preservation. `web-ui --data-root "$R"`
lists the workers' separate DBs under `R=<task-trajectory>/profiler`; its path is
also recorded in the launch manifest's `profiler` field.
Treat that shared experimental store as private; it is not an isolation boundary
against hostile same-UID worker code.

With the optional Linux kernel helper installed **on the host**, the profiler's
launch-scoped observer manager connects the existing Disk and Network collectors
through separate scoped sockets. The deployment owner needs its ordinary sudo and
Docker access; no root manager or Docker socket is given to a worker. `worker/`
is mounted read-only and `host/` is never mounted. Worker private control state
stays under the launch directory. Without a verified counter source that metric
is unavailable, never synthesized as zero. Neither model routing nor grading uses
these sockets. To exercise the real 2-worker, mock-inference acceptance test
(including measured payloads, wrong-scope denial and observer removal), use
`python3 -B tests/profiled_workers/run.py "$STORAGE"` on this installation.
Both installed and candidate bundles use the same acceptance criterion: each
worker needs a nonempty native set of request IDs and durations matching its DB.
`verification.json` keeps the resource checks separate; absent LLM evidence
(`NOT_VERIFIED`, as with 1.0.70) or mismatched evidence cannot pass full acceptance.

The machine's `.infra/config/launch.json` defines the public upstream URL,
worker proxy base URL and local worker image tag. Put `LLM_UPSTREAM_TOKEN`
in `.infra/home/.pbench-upstream.env` (mode 600) or supply it in the caller's
environment. Provider credentials are not part of team configs or `launch.json`.
Treat `.env` and generated Compose as private. New files use mode 600 and
private directories mode 700. Every launch generates its own inputs from the team
and machine settings; saved experiment outputs are never used as launch inputs.
`ENV_DIR` and `PBENCH_COMPOSE_DIR` are set for that invocation only. Archived
trajectories and `runs/output/` remain inputs for post-run analysis.

If the dedicated engine is stopped, start its dedicated systemd service:

```bash
sudo systemctl start agenshjuheon-engine.service
```

Use the Agensh launcher above to start tasks: it enters the isolated engine only for a real
launch. For a new task, prepare the test blobs and worker image once (see the
image build section); you do not need a saved profile or Compose file.

The wrapper redirects even `sudo docker` to the private engine.
`.infra/config/systemd/agenshjuheon.slice` retains the release policy: `MemoryMax=80%`,
`MemorySwapMax=0`, and `TasksMax=120000`, without a CPU quota.
Both the private engine and its container cgroups are descendants of this slice.
The original per-container resource limits are unchanged.
`agenshjuheon-reboot-guard.service` runs the original guard script through the
private wrapper, after `agenshjuheon-engine.service` reports readiness. Both
services are enabled at boot; experiments are not automatically resumed.
No existing host Docker service, data root or network is modified.
The launcher checks these actual units through `PBENCH_SLICE` and
`PBENCH_REBOOT_GUARD_UNIT`, whose defaults remain the original unit names.
Docker uses its default daemon shutdown timeout (15 seconds); no local override
is applied.

`PBENCH_CGROUP_PARENT` overrides the generated team's cgroup parent; its default
remains `pbench.slice`. `COMPOSE_OVERLAY` can append a deployment-specific Compose
file; the standard deployment is unchanged when it is unset.
`ENV_DIR` selects the profile directory for both generation and execution.
`PBENCH_OUTPUT_DIR` selects driver/build logs and task outputs;
`PBENCH_COMPOSE_DIR` selects generated Compose files. When unset, all three retain
their original checkout-relative defaults. Compose asset paths remain relative
to the checkout's `docker/` directory even when generated files live elsewhere.
The profile generator honors `DATA_ROOT`; the local wrapper sets it to `.infra/state`.
The local override only places the original `egress-proxy` in the private cgroup.
The unmodified `scripts/strip_metadata_proxy.py` retains the release's request
normalization, buffering, retry and timeout behavior. Workers remain on the
internal network. The workspace entry point supplies
`PBENCH_AGENT_BASE_URL=http://egress-proxy:4180/v1` and
`LLM_UPSTREAM=http://10.0.2.2:8536` from the machine settings **before**
profile generation; do not hand-edit generated files.
Only the upstream endpoint points at the existing host Copilot proxy.
The earlier 128 GiB/16-core/30,000-PID caps, custom nginx model relay and Docker
log-rotation limits were removed on 2026-10-25; completed runs retain their
original recorded conditions and are not retroactively changed.
Generated profiles and shutdown archives contain credentials; keep them private.
The custom study supervisor and its generated reports were removed. No additional
run controller or automatic hold policy is installed.

Use Linux with Docker Engine, Compose v2, systemd and cgroup v2. Host tools
include Bash, Make, Python 3.11+, Git, curl, jq, rsync, `envsubst`, `flock` and `uv`.
The scripts require passwordless `sudo` for Docker and container-owned data.

Install the [memory slice](docker/pbench.slice) and
[reboot-guard unit](docker/pbench-reboot-guard.service) once, replacing the
unit's `/opt/agensh` path with this checkout:

```bash
sudo cp docker/pbench.slice /etc/systemd/system/
sed "s|/opt/agensh|$PWD|g" docker/pbench-reboot-guard.service \
  | sudo tee /etc/systemd/system/pbench-reboot-guard.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable pbench-reboot-guard.service
```

On a shared host, reuse working guards and their existing checkout path.
Do not restart Docker, move shared image tags or stop other experiments.
The [guard script](scripts/pbench_reboot_guard.sh) stops all running
`omcgitea-*` Compose projects after reboot, retaining their data; it does not
check driver liveness. Its `PBENCH_GUARD_DRY_RUN=1` mode previews that scope.
Preflight requires a configured slice and enabled guard.

Install ProgramBench separately. Release validation used v1.2.5 at this commit:

```bash
git clone https://github.com/facebookresearch/ProgramBench.git /path/to/programbench
git -C /path/to/programbench checkout 27f02157c785f8da3647aa6dbbe6b9137f99f10e
uv sync --project /path/to/programbench --frozen
export PROGRAMBENCH_REPO=/path/to/programbench
```

Follow the [upstream inference guide](https://github.com/facebookresearch/ProgramBench/blob/main/docs/README.md#inference)
for evaluator prerequisites. Download each selected task's blobs with
`uv run --project "$PROGRAMBENCH_REPO" programbench blob sync TASK_ID` before
inference to catch access and disk-space failures early.

## Configure the experiment

Pass full instance IDs from the ProgramBench task registry. There is no
Agensh task allowlist. Use the full ID for test blobs, cleanrooms, submissions
and evaluation. The worker image and Compose profile instead use a short key
derived from the full ID (including owner and revision); print it with
`python3 tools/pbench_task.py jgm__pandoc.5caad90`. Old worker tags are not
silently substituted. A verified existing image can be tagged with its new
name without rebuilding or replacing the original.

Set `TASKS` explicitly for low-level scripts; their defaults are examples.
Within a managed launch, task order selects offsets inside its leased network
block. To run many tasks, split them across launches if the block is full.
When using the profile generator directly for independent concurrent runs,
supply disjoint `PORT_BASE` and `SUBNET_OCTET` ranges yourself.

Single-task example:

```bash
export TASKS='jgm__pandoc.5caad90'
export WORKERS=8 HOURS=6
export RUN_ID="$(date -u +%Y%m%dt%H%M%Sz)"
export PBENCH_EVAL_PYTEST_ADDOPTS='--rootdir=.'
```

The pytest option is appropriate for this example's branch-relative test
identities; review [evaluation options](#score) when selecting other tasks.

Example of a five-task team run:

```bash
export TASKS="\
jgm__pandoc.5caad90 \
gromacs__gromacs.665ea4c \
universal-ctags__ctags.243595e \
php__php-src.c891263 \
ffmpeg__ffmpeg.360a402"
```

Keep the same `TASKS`, `WORKERS` and `HOURS` for preparation and launch. Tasks
run in the listed order with a separate `HOURS` budget each. Evaluator options
apply to the whole sequence; use separate invocations when options differ.
For standalone baselines, prepare one configuration and fresh run ID per task.

Keep gateway credentials in `~/.pbench-upstream.env`, mode 600:

```dotenv
LLM_UPSTREAM=https://your-gateway.example
LLM_UPSTREAM_TOKEN=replace-with-your-bearer-token
REASONING_EFFORT=high
```

`LLM_UPSTREAM` is the base URL without `/v1/responses`. Exported values override
this file. The egress proxy injects the real credential; workers receive only a
local proxy credential. Generated profiles contain secrets and must stay private.

Generate profiles with [pbench_gen_env.sh](scripts/pbench_gen_env.sh):

```bash
bash scripts/pbench_gen_env.sh
```

The script derives task slugs, image names, ports and subnets, preserves local
passwords and writes mode-600 `.env.pbench-single-node-<task-slug>` files.
`PROFILE_SUFFIX` adds an optional suffix; each profile gets a separate data
root. For commands using `PROFILE`, set it to the `PROFILE` value in the
selected generated file. Regeneration overwrites manually added tuning keys.

### Host-loopback model APIs

A container cannot reach a host's loopback-only listener through its own
`127.0.0.1`. Use [strip_metadata_proxy.py](scripts/strip_metadata_proxy.py) as a
relay reachable from Docker. For example, in a persistent terminal or service:

```bash
UPSTREAM=http://127.0.0.1:8000 LISTEN_HOST=172.17.0.1 LISTEN_PORT=8000 \
UPSTREAM_RETRY_ATTEMPTS=1 python3 scripts/strip_metadata_proxy.py
```

Replace these example addresses with the API listener, Docker host gateway
(`ip -4 addr show docker0`) and an available relay port. Set `LLM_UPSTREAM` in
the launch environment to the relay's base URL. Leave `UPSTREAM_AUTH_TOKEN`
unset on this relay to preserve the incoming credential; the experiment's
own egress proxy supplies it. Keep the relay running through inference, and
verify the real model route from an egress container. A `/healthz` response
only verifies the relay listener.

## Build images

Reference extraction, worker builds and evaluation all use
`task_cleanroom_v6`. Replace `__` with `_1776_` in the task ID to get its
official image, `programbench/<mapped-task-id>:task_cleanroom_v6`.
Pull the images for the selected tasks before building workers.

Build the shared images from their checked-in Dockerfiles. The table supplies
the Dockerfile, output tag and build context for
`sudo docker build -f DOCKERFILE -t IMAGE CONTEXT`:

| Dockerfile | Default image | Context |
|---|---|---|
| [agent/Dockerfile.base](agent/Dockerfile.base) | `omcgitea-agent-base:pbench` | `agent/` |
| [mini-router/Dockerfile](mini-router/Dockerfile) | `omcgitea-mini-router:local` | `mini-router/` |
| [board-service/Dockerfile](board-service/Dockerfile) | `omcgitea-board:local` | `board-service/` |
| [secret-service/Dockerfile](secret-service/Dockerfile) | `omcgitea-secret-service:local` | `secret-service/` |
| [tools/llm/Dockerfile](tools/llm/Dockerfile) (Azure teams only) | `omcgitea-azure-egress:local` | repository root |
| [docker/bootstrap/Dockerfile](docker/bootstrap/Dockerfile) | `omcgitea-bootstrap:local` | `docker/bootstrap/` |

Then use [pbench_build_pertask_images.sh](scripts/pbench_build_pertask_images.sh)
for the selected workers:

```bash
JOBS=1 bash scripts/pbench_build_pertask_images.sh
```

It builds `omcgitea-agent-<task-slug>:pbench`, records installed-tool checks and
writes per-task logs plus `out/pertask-build/summary.txt`. Require
`board=True copilot=yes` in each successful result.
`JOBS` limits build concurrency; use one build at a time on a shared host.
The helper builds worker images only and requires the base artifact above.

To select another pinned Copilot CLI, set `COPILOT_CLI_VERSION` and a **new**
`TAG` on the worker build (for example `COPILOT_CLI_VERSION=1.0.116-5
TAG=copilot-1.0.116-5`). This does not rebuild ProgramBench cleanrooms or
change previous images. The build checks the actual CLI version using ACP.
It preserves the explicit `--no-remote` option where supported; for a CLI
which explicitly rejects that option as removed, the build must instead
observe `remoteSteerable=false` in a fresh native ACP session. Unknown
startup errors or unverified remote settings fail the build.

Set `AGENT_IMAGE_TAG` in the storage root's `.infra/config/launch.json` to
select the validated tag. On a real managed launch the worker tag is
resolved to an immutable local image ID before Compose inputs are sealed.
`worker-runtime.json` in each task trajectory contains the original image
reference, that ID and the CLI version reported by that image for a Copilot-only team. Mixed teams record the verified IDs/versions per runtime and the assignment per worker; the Actions runner uses the base Copilot image ID. Team snapshots
describe worker/model assignments and no longer guess a runtime version.
`--prepare-only` remains offline and does not invent an image ID or version.
Bootstrap, secret-service and the optional Azure gateway have Compose build
definitions, but are not built during startup. Prepare them explicitly with
`make build PROFILE=...` or the corresponding `docker build` in the dedicated
engine. Router and board use their documented build commands; fetch missing
third-party images explicitly. The team snapshot/archive helper requires rsync.

### Fresh builds and private image tags

For an uncached experiment, build each project image with `--no-cache` under
new tags. Record upstream image digests; on a shared host, pull a resolved
digest rather than moving shared tags. The artifact base contains the upstream
Gitea MCP binary; its first build needs access to `docker.gitea.com`.

The worker helper supports `TAG` for its output, but uses the fixed
`omcgitea-agent-base:pbench` artifact and Docker's build cache. To use a private
base or an uncached worker build, invoke [agent/Dockerfile](agent/Dockerfile)
directly. Set `AGENT_BASE_IMAGE` and `AGENT_IMAGE` to private output names and
`CLEANROOM_IMAGE` to the selected task's official v6 image:

```bash
sudo docker build --no-cache -f agent/Dockerfile.base -t "$AGENT_BASE_IMAGE" agent/
sudo docker build --no-cache -f agent/Dockerfile \
  --build-arg TASK_IMAGE="$CLEANROOM_IMAGE" \
  --build-arg AGENT_BASE_IMAGE="$AGENT_BASE_IMAGE" -t "$AGENT_IMAGE" .
```

Repeat the worker build for each selected task. Build the shared services
from the table with private tags and `--no-cache` as well. If Docker's default
build bridge is unavailable, `RUN` steps may need `--network host`.

The [profile generator](scripts/pbench_gen_env.sh) accepts these image overrides
when exported before generation:

| Setting | Value |
|---|---|
| `AGENT_IMAGE_TAG` | Tag used for every `omcgitea-agent-<task-slug>` image |
| `MINI_ROUTER_IMAGE` | Complete router image name |
| `BOARD_IMAGE` | Complete board image name |
| `BOOTSTRAP_IMAGE` | Complete bootstrap image name |
| `SECRET_SERVICE_IMAGE` | Complete token-service image name |

Build outputs and generated profile values must agree. `TAG` controls the
worker builder; `AGENT_IMAGE_TAG` controls profile generation. Preflight checks
the baked worker entrypoint and rejects stale router/board images. See the
[agent guide](agent/README.md) for pinned tools and runtime mounts.

## Launch

Use [launch_single_node.sh](scripts/launch_single_node.sh) for preflight and
team launch, with the configured environment still exported:

```bash
PREFLIGHT_ONLY=1 bash scripts/launch_single_node.sh
mkdir -p out
setsid nohup bash scripts/launch_single_node.sh \
  > out/single-node.launch.log 2>&1 < /dev/null &
```

Preflight checks all selected profiles, images, empty state, subnet capacity,
prompt mounts and rendered worker counts. It makes a small live model request
and starts temporary image-check containers. Launch only after it passes.

The launcher uses [lib_launch.sh](scripts/lib_launch.sh) and
[pbench_chain.sh](scripts/pbench_chain.sh) to sequence tasks and overlap
completed-task evaluation with the next task. [pbench_run.sh](scripts/pbench_run.sh)
handles service startup, task seeding, kickoff messages, reminders, idle nudges,
submission export and shutdown.

| Artifact | Location |
|---|---|
| Driver log | `out/single-node.driver.log` |
| Per-task chain logs | `out/chain-<profile>.{log,summary}` |
| Rollout log | `out/pbench-<task-id>-single-node.<RUN_ID>.log` |
| Trajectory | `${TRAJ_ROOT:-~/pbench-trajectories}/<task-id>.single-node.<RUN_ID>/` |

### Concurrent runs

Use a separate checkout fixed at a recorded commit for each run. Choose a
unique `RUN_ID` for archives and export `PROFILE_SUFFIX`, `PORT_BASE` and
`SUBNET_OCTET` before profile generation to isolate Compose state. For example:

| Workers | `PROFILE_SUFFIX` example | `PORT_BASE` | `SUBNET_OCTET` |
|---|---|---|---|
| 8 | `cohort-w8` | 24400 | 249 |
| 32 | `cohort-w32` | 24800 | 250 |

Check host routes, ports and generated profiles before using these example
ranges. Actual offsets and subnet sizes depend on the task and worker count.
Suffixes use lowercase letters, digits and hyphens, beginning with a letter or
digit. `RUN_ID` alone does not isolate Compose. Keep outputs and data empty,
use private image tags, and retain `PROFILE_SUFFIX` for preflight and launch.
Rendered Compose output contains credentials; keep it private with mode 600.

Delayed launches use host-managed systemd services/timers with the absolute
checkout path, explicit environment and `Restart=no`. Allow for archive and
evaluation overhead, and arrange startup after Docker and the reboot guard.
Record scheduled and actual start times and verify native agent activity.

For larger teams, set `MM_MAX_USERS_PER_TEAM` above the worker count plus
administrators; its default is 200. Review `MYSQL_MAX_CONNECTIONS` (default
1,000), since each router can use four connections. These settings do not
scale automatically with `WORKERS`; reapply them after profile regeneration.

## Standalone single-agent baseline

[launch_single_agent.py](scripts/launch_single_agent.py) runs the standalone
baseline from JSON. It handles cleanroom seeding, private prompts, isolation
checks, snapshots,
[ACP continuation](scripts/acp_driver.py), export and optional evaluation.
Use [the standalone prompt guide](prompts/single-agent/README.md) for its timing
and prompt behavior.

Create a private model environment file, mode 600, with the selected gateway
or relay and credential:

```dotenv
UPSTREAM=https://your-gateway.example
UPSTREAM_AUTH_STYLE=bearer
UPSTREAM_AUTH_TOKEN=replace-with-your-bearer-token
```

Create `baseline.json`, also private, using this configuration template.
Replace angle-bracket fields and absolute paths. Match `hours` and
`deadline_seconds`, and choose unused Docker subnets:

```json
{
  "task": "<task-id>",
  "model": "gpt-5.6-sol",
  "reasoning_effort": "high",
  "hours": 6,
  "deadline_seconds": 21600,
  "project": "omcgitea-pbench-single-agent-<run-id>",
  "agent_image": "omcgitea-agent-<task-slug>:<image-tag>",
  "cleanroom_image": "programbench/<mapped-task-id>:task_cleanroom_v6",
  "run_dir": "/absolute/path/to/new-run-directory",
  "model_env_file": "/absolute/path/to/model.env",
  "programbench_repo": "/absolute/path/to/pinned-programbench",
  "subnet_default": "10.177.242.0/24",
  "subnet_egress": "10.177.243.0/24"
}
```

Use a lowercase alphanumeric/hyphen run ID, a new run directory and the worker
image built for that task. Optional fields are `snapshot_seconds` (default
1200), `skip_eval` (default false) and `pytest_addopts` (see [Score](#score)).
The launcher requires `gpt-5.6-sol` with high effort. It starts only the worker
and proxy, publishes no host ports and reads credentials from `model_env_file`.

Run the entrypoint in a persistent terminal or a systemd service
with `Restart=no`; for a service, use the caller's UID/GID, this checkout as
working directory, `pbench.slice` and at least 12 minutes of stop grace:

```bash
python3 scripts/launch_single_agent.py --config /absolute/path/to/baseline.json
```

The launcher refuses reused state, records provenance in `run_dir/provenance.json`
and lifecycle in `status.json`, and writes native activity to `cc.log`.
Submission and evaluation are under `run_dir/out/<task-id>/`. Preserve the
recorded revision, image IDs and reference hash with these outputs.

## Score

The chain only scores a task with a successful **runner** exit, a matching
exported submission and verified worker shutdown archives. It uses the
task/run-specific `pbench-<task>-<suffix>.rc` (published by atomic rename) or
its trajectory copy `run.rc`; if both exist they must agree. `RUN_FAILED` or
`EXPORT_FAILED` in the task output or its snapshot veto evaluation. This is
the same check for a fresh run, resume and `PHASE=eval`. Profiler coverage
status is independent of this receipt. Also check `error_code` and
`test_branch_errors`: ProgramBench can exit zero with incomplete branches.

For pytest-based branches, submitted project configuration can change JUnit
test identities. The [Docker shim](scripts/pbench-docker-sudo.sh) can append
`PBENCH_EVAL_PYTEST_ADDOPTS='--rootdir=.'` when identities should be relative to
the branch working directory. For standalone runs, put the same value in
`pytest_addopts`; exported team options are not copied into the JSON config.
Choose options for the selected evaluator and inspect test-identity warnings.

The chain's `SCORE` line counts raw attempts. Use
[pbench_score_report.py](tools/pbench_score_report.py) for the canonical-kept
score computed by ProgramBench's own helpers. Set `TASK_ID` to the full task ID
and `RUN_DIR` to a directory containing `<task-id>/<task-id>.eval.json`:

```bash
uv run --project "$PROGRAMBENCH_REPO" \
  python tools/pbench_score_report.py "$RUN_DIR" "$TASK_ID"
```

For standalone runs, `RUN_DIR` is `run_dir/out`. Team archives store the JSON
at `<trajectory>/out/<task-id>.eval.json`; copy it into the expected nested
layout for reporting. Record the evaluator revision with the score.

Preserve the original JSON after evaluation failures. Resolve the external
error and rerun evaluation on the unchanged submission. ProgramBench v1.2.5
retries incomplete branches without `--force`; completed branches are retained.
Inference does not need to be repeated. Evaluation and archiving are implemented
in [pbench_chain.sh](scripts/pbench_chain.sh).

## Stop and recover

For team lifecycle operations, set `PROFILE` to the selected generated profile
and use the [Makefile](Makefile):

```bash
make down PROFILE="$PROFILE"   # Stop and preserve data.
make clean PROFILE="$PROFILE"  # Stop and delete this profile's data.
```

Stop a standalone service through its own systemd unit, or signal its launcher
when using a terminal. The launcher verifies shutdown before export and retains
state on failure.

[archive.py](agent/archive.py) seals and verifies HOME/workspace archives at
`agents/<worker>/shutdown/<boot-id>/state.tar.gz`, including Git and ignored
files. [pbench_chain.sh](scripts/pbench_chain.sh) copies trajectories, verifies
both copies and refuses cleanup after incomplete archives or failed copies.
Inspect those artifacts before destructive cleanup.

If evidence is missing, ambiguous or contradictory, the chain does not infer
success from a tarball, re-export over it, start paid inference again, or
clean unclaimed profile data. Preserve it for manual recovery. A successful
legacy run with its original `.rc` can still be validated without a `run.rc`
copy. After `EXPORT_FAILED`, the repository remains in profile data or its archived
trajectory. Recover committed source with [pbench_submission.py](tools/pbench_submission.py)
before scoring. Existing output or profile data must be preserved before a
fresh launch; the runner rejects leftover state.

## Experimental conditions and release differences

The team budget includes staggered startup. This checkout submits one worker/router
pair every 3 seconds from the outset (at most 16 activations in flight). Unlike
the original 30-second/3-second ramp, there is no fixed 20-second settle wait.
Each pair must start, expose its ACP socket, and ingest its own kickoff DM in
the router queue within 120 seconds of submission. Spacing and timeout use
the actual submission clock. A timed-out group retains its slot during TERM
grace without blocking other free slots. Posting the DM does not prove
receipt; delivery is not retried on an ambiguous POST. Model completion
is not part of bring-up. A missing worker fails the run, with its ID in the log.
`PBENCH_WAKE_STAGGER_S` sets the constant interval at the low-level runner.
The previous fast-phase, switch-point, and settle settings no longer apply.
Later workers still get less time. The ramp can overrun the budget and is
followed by a minimum 60-second wait. Deadline reminders start
after the ramp and can be skipped when their target time has passed.

The team idle watchdog nudges workers after 600 seconds of inactivity, checked
every 60 seconds. The standalone [ACP driver](scripts/acp_driver.py) resumes
immediately after a completed turn and recovers silent requests after 600
seconds. The team ACP silence watchdog defaults to 20 minutes
(`MINI_ROUTER_STUCK_MS=1200000`).

The team exports committed Git HEAD before stopping routers, CI and workers;
workers then get up to 600 seconds to seal archives. Export duration can affect
the cutoff, but shutdown work does not enter that submitted HEAD. The standalone
launcher snapshots by staging and committing non-ignored changes, stops and
archives the worker, then commits remaining changes before export. Its final
submission can include work made during cancellation. Record these differences
and active prompt intervals when comparing team sizes or the standalone
baseline.

Agents share the same peer role. Bootstrap allows PR merges with zero required
approvals while restricting direct pushes to main; the CI merge gate is disabled.
See the [board guide](board-service/README.md) for shared-context behavior,
[router guide](mini-router/README.md) for messaging and notices, and
[worker configuration](agent/config/README.md) for tool exclusions.

This release pins Copilot 1.0.70 and Mattermost MCP 0.5.1, uses a 1 MiB inline
tool-output threshold and verifies graceful shutdown archives. It uses the
recommended v6 cleanroom for reference extraction, workers and evaluation.
The historical main experiment seeded the older `task_cleanroom` reference;
its binary differs from v6 even when version strings match. These infrastructure
updates mean a new release run should record its own revision rather than claim
exact historical reproduction.

Workers run as UID/GID 10000 and can execute the root-owned, mode-0111 reference
at `/opt/pbench/executable` without reading its bytes. Worker networks restrict
external access to model egress. Workers have a 64 GiB limit and routers 8 GiB;
these are ceilings, not reservations. Team containers use the 80%-of-host-RAM
`pbench.slice`; the evaluation Docker shim separately caps memory per container.
Record host resources, competing load, gateway capacity, image digests and
rendered settings when comparing results. Keep prompts fixed; changes to
continuation or idle policy create a different experimental condition.

## Security and support

Report security vulnerabilities privately as described in
[SECURITY.md](SECURITY.md).
Use [GitHub Issues](https://github.com/microsoft/Agensh/issues) for bugs,
configuration questions and feature requests. Include the commit, launch path,
steps to reproduce and relevant logs with credentials removed. Support is
limited to these resources. This project is licensed under the [MIT License](LICENSE).

The token service reads bootstrap-issued tokens from its read-only mount. It
validates complete agent identifiers and checks that token paths resolve within
`SECRET_SERVICE_TOKENS_DIR`. Rejected HTTP requests close their connection;
startup logs omit the token storage path.

The board's `POST /board/{board_id}/lifecycle` export keeps the existing
`{board_id}.jsonl` filename under `BOARD_LIFECYCLE_DIR` (default
`/data/lifecycle`). Traversal and symlinks that resolve outside that directory
return HTTP 400 before creating directories or writing files. Board membership
and the operator exception still apply.

## Contributing

This project welcomes contributions and suggestions.  Most contributions require you to agree to a
Contributor License Agreement (CLA) declaring that you have the right to, and actually do, grant us
the rights to use your contribution. For details, visit [Contributor License Agreements](https://cla.opensource.microsoft.com).

When you submit a pull request, a CLA bot will automatically determine whether you need to provide
a CLA and decorate the PR appropriately (e.g., status check, comment). Simply follow the instructions
provided by the bot. You will only need to do this once across all repos using our CLA.

This project has adopted the [Microsoft Open Source Code of Conduct](https://opensource.microsoft.com/codeofconduct/).
For more information see the [Code of Conduct FAQ](https://opensource.microsoft.com/codeofconduct/faq/) or
contact [opencode@microsoft.com](mailto:opencode@microsoft.com) with any additional questions or comments.

## Trademarks

This project may contain trademarks or logos for projects, products, or services. Authorized use of Microsoft
trademarks or logos is subject to and must follow
[Microsoft's Trademark & Brand Guidelines](https://www.microsoft.com/legal/intellectualproperty/trademarks/usage/general).
Use of Microsoft trademarks or logos in modified versions of this project must not cause confusion or imply Microsoft sponsorship.
Any use of third-party trademarks or logos are subject to those third-party's policies.
