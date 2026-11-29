# Compose and benchmark utilities

Host utilities used by the [launch scripts](../scripts/README.md) to configure
team runs and exchange artifacts with ProgramBench.

| File | Purpose |
|---|---|
| `gen-compose-prod.py` | Emits the shared-service base and one worker/router pair per configured agent |
| `pbench_submission.py` | Extracts cleanroom workspace assets and exports committed source as `submission.tar.gz` |
| `pbench_score_report.py` | Reports raw/CLI and canonical-kept scores through ProgramBench's own helpers |
| `team_config.py` | Validates count/model/endpoint teams, freezes worker assignments and generates readable run IDs |

Post-run extraction, checkpoint evaluation, plots and replay generation live in
the sibling [analysis package](../../analysis/README.md), not in the runtime tools.
The launcher and mixed-model runtime do not depend on that package.

The generator reads `PBENCH_WORKERS_PER_TEAM` (default 16 when called directly)
and leaves Compose `${…}` placeholders for profile substitution. Make writes
its output to ignored `docker/_gen-prod.<profile>.yml` and applies the
[team overlay](../docker/docker-compose.pbench.yml). Profile generation
normally supplies the experiment's worker count explicitly.

The team runner's `seed_cache.py` calls submission `seed` once per image ID
and extractor version, isolates each writable workspace, and reuses the
execute-only reference file across runs and archives. Submission `seed` itself
copies `/workspace` from a created cleanroom container,
moves the reference executable outside the source tree and removes inherited
Git metadata. `export` archives Git HEAD, removes a root `executable`, and
ensures root `compile.sh` exists, supplying a Make/C fallback when absent.
Only committed source is exported; build output is recreated during evaluation.

Set `RUN_DIR` to the completed results directory and `TASK_ID` to the selected
task. Run the score reporter in the pinned ProgramBench environment:

```bash
uv run --project "$PROGRAMBENCH_REPO" \
  python tools/pbench_score_report.py "$RUN_DIR" "$TASK_ID"
```

Its canonical-kept result collapses repeated test identities and is the score
used for comparisons. Record the evaluator revision alongside that result.

## Mixed-model teams

Pass a single reusable JSON file to the launcher. For example, the
`config/teams/budget-matched/` directory holds separate Copilot and Codex
definitions for each team composition. From the Agensh checkout, use
`./scripts/launch_single_node.sh --storage-root <disk> --team-config config/teams/budget-matched/sol-16-copilot.json --task <instance-id> --minutes <N>`. Add `--prepare-only` for offline
generation/validation. The following low-level interface remains available.

The optional `AGENT_CONFIG` points to a JSON file with only an `agents` array:

```json
{
  "agents": [
    {"count": 2, "model": "gpt-6-astra"},
    {"count": 4, "model": "gpt-5.1", "endpoint": "https://mcg-openai-eastus2.openai.azure.com/"},
    {"count": 2, "model": "gpt-5.4", "endpoint": "https://MCG-AIService-WestUS3.openai.azure.com/openai/v1/"}
  ]
}
```

`count` defaults to one. Entries expand in order into `pbench-worker1..N`;
their sum replaces `WORKERS`. An explicitly conflicting `WORKERS` is an error.
Omitting `endpoint` keeps the existing Copilot proxy. No team config keeps the
legacy homogeneous path. Task selection, deadlines, tools and collaboration
prompts are unchanged; model choice does not assign leadership.

[`llm/providers.py`](llm/providers.py) owns the explicit endpoint/model presets,
deployment names, API versions, protocols, Entra scope, high reasoning effort
and conservative 272000 prompt-token budgets. Unknown combinations fail, never
fall back. The two registered Azure endpoints use native Chat Completions
(EastUS2) and versionless Responses (WestUS3), respectively. Both retain Copilot
CLI 1.0.70 as the agent harness.
`gpt-5.6-luna`, like `gpt-5.6-sol`, is registered for the existing Copilot proxy
with Responses, high effort and the 272000-token prompt budget.

Pass the same `AGENT_CONFIG` to `pbench_gen_env.sh` and `launch_single_node.sh`.
Use a new `PROFILE_SUFFIX` so existing profiles/data are not reused. Generation
freezes a secret-free resolved snapshot next to generated Compose; changing
the config or resolver requires regenerating the profile. The launcher checks
this snapshot and probes each distinct model/endpoint with a real tool round
trip before starting tasks. `PREFLIGHT_ONLY=1` retains its existing meaning:
validate only, no benchmark launch. Azure preflight requires the dependencies
in [`llm/requirements.txt`](llm/requirements.txt) in the launch Python runtime.

Azure routes use the new `omcgitea-azure-egress:local` image from
[`llm/Dockerfile`](llm/Dockerfile). Gateways share an endpoint/model route, not a
worker. The host Azure CLI must already be logged in with inference access.
`AZURE_CONFIG_DIR`, when set at profile generation, selects that login cache;
otherwise the OS user's `.azure` directory is used (not the isolated HOME).
Only gateways mount it read-only. They copy the required CLI cache files to a
private temporary directory and use `DefaultAzureCredential` with managed
identity excluded and automatic bearer-token renewal. No host credential
cache is written by a gateway and no cache/token is mounted into a worker or
preserved in a trajectory. Workers keep their existing isolated network.

The auto-generated run ID is
`n<N>_<model>x<count>_..._<UTC time>_<8-char settings hash>`. Only the team-name
portion is truncated to 64 characters with `...`; timestamp/hash are retained.
The hash includes worker order and endpoint/provider settings. Repeated models
are aggregated in the name only, not in worker assignments.

Before a task starts, its exact mapping, input config, CLI version and resolver
hashes are saved as `<trajectory-dir>/<task>.single-node.<run-ID>/team_config.json`.
`--trajectory-dir` only selects the archive destination; relative paths start
under `<storage-root>/runs/` (default: `trajectories/`).
No authentication material is included. Replay and cached metrics use this
archived mapping, never current presets. Custom destinations also carry a small
`launch.json` for offline duration and evaluation lookup.
New replays go to `analysis/reports/replays/<run-ID>/<task>-n<N>.html`; old runs keep their
existing layout and have no inferred model assignment. Activity rows show
worker/model labels; performance legends identify the team and its settings
hash. Existing native log, evaluation and CSV scoring formats are preserved.
