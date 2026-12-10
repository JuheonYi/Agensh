"""Prepare a private launch, then delegate execution to the existing isolated launcher."""
import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

if __package__:
    from . import team_config, topologies, worker_runtimes
    from .pbench_task import PORT_BLOCK_SIZE, profile_names
else:
    import team_config, topologies, worker_runtimes
    from pbench_task import PORT_BLOCK_SIZE, profile_names

SOURCE = Path(__file__).resolve().parents[1]
CODE_ROOT = SOURCE.parent


def cli():
    p = argparse.ArgumentParser(prog="launch_single_node.sh", description=__doc__, allow_abbrev=False)
    p.add_argument("--storage-root", required=True, type=Path,
                   help="Provisioned storage directory containing datasets/, runs/ and .infra/ (not the code checkout)")
    p.add_argument("--trajectory-dir", type=Path, metavar="PATH",
                   help="Trajectory destination, absolute or relative to STORAGE_ROOT/runs/ (default: trajectories)")
    p.add_argument("--helper-dir", type=Path, help="Trusted directory containing workspace-env and in-env (default: STORAGE/.infra/bin)")
    p.add_argument("--team-config", required=True, action="append", type=Path, metavar="PATH",
                   help="One team JSON file (relative to the caller's directory or absolute)")
    p.add_argument("--topology", choices=topologies.TOPOLOGIES, default="self-organized",
                   help="Team role assignment (default: self-organized)")
    p.add_argument("--task", required=True, action="append", help="ProgramBench instance ID (repeatable)")
    p.add_argument("--minutes", required=True, type=int, help="Inference budget per task")
    p.add_argument("--profile", action="store_true", help="Record the workers of each task in its trajectory/profiler directory")
    p.add_argument("--prepare-only", action="store_true",
                   help="Generate private files and validate Compose locally; no containers, model calls or evaluation")
    a = p.parse_args()
    if len(a.team_config) != 1:
        p.error("pass exactly one --team-config PATH per launch")
    a.team_config = a.team_config[0].expanduser().resolve(strict=True)
    if not a.team_config.is_file():
        p.error(f"--team-config must point to a file, not a directory or special file: {a.team_config}")
    if a.minutes < 1:
        p.error("expected a positive integer minute budget")
    if len(set(a.task)) != len(a.task) or any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", t) for t in a.task):
        p.error("invalid or duplicate task ID")
    return a


def trajectory_destination(path, storage, default):
    if path is None:
        return Path(default)
    path = path.expanduser()
    runs = (storage / "runs").resolve()
    destination = (runs / path).resolve()
    if not path.is_absolute() and not destination.is_relative_to(runs):
        raise ValueError("relative --trajectory-dir must stay under STORAGE_ROOT/runs/; use an absolute path otherwise")
    if destination.exists() and not destination.is_dir():
        raise ValueError(f"--trajectory-dir is not a directory: {destination}")
    return destination


@contextmanager
def network_slot(root):
    """Round-robin disjoint port blocks and /16s. Hold a slot through the actual launch."""
    slots = root / ".slots"
    slots.mkdir(exist_ok=True)
    with (slots / "cursor").open("a+") as cursor:
        fcntl.flock(cursor, fcntl.LOCK_EX)
        cursor.seek(0)
        start = int(cursor.read() or 0)
        for i in range(64):
            n = (start + i) % 64
            lease = (slots / str(n)).open("a")
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                lease.close()
                continue
            cursor.seek(0)
            cursor.truncate()
            cursor.write(str((n + 1) % 64))
            break
        else:
            raise ValueError("all launch network slots are in use")
    with lease:
        # Each slot has its own port block and private /16 for the task subnets.
        yield 35000 + n * PORT_BLOCK_SIZE, 80 + n


def machine_env(infra, helpers, requirements):
    machine = json.loads((infra / "config/launch.json").read_text())
    allowed = {"AGENT_IMAGE_TAG", "LLM_UPSTREAM", "PBENCH_AGENT_BASE_URL"}
    if not isinstance(machine, dict) or set(machine) - allowed:
        raise ValueError("invalid .infra/config/launch.json")
    needed = {"AGENT_IMAGE_TAG"}
    if requirements.upstream:
        needed.add("LLM_UPSTREAM")
    if requirements.worker_base:
        needed.add("PBENCH_AGENT_BASE_URL")
    for key in sorted(needed):
        value = machine.get(key)
        if not isinstance(value, str) or not value or any(c.isspace() for c in value):
            raise ValueError(f"selected team requires a valid {key} in .infra/config/launch.json")
    machine = {k: machine[k] for k in needed}
    # Do not let unrelated shell/Compose/Make options override a frozen profile.
    keys = ("PATH HOME USER LOGNAME LANG LC_ALL AGENSH_CODE_ROOT AGENSH_SOURCE_ROOT AGENSH_STORAGE_ROOT DOCKER_HOST DOCKER_CONFIG UV_CACHE_DIR UV_PYTHON_INSTALL_DIR "
            "UV_PROJECT_ENVIRONMENT HF_HOME PIP_CACHE_DIR TMPDIR PROGRAMBENCH_REPO PROGRAMBENCH_BLOB_DIR "
            "DATA_ROOT PBENCH_OUTPUT_DIR TRAJ_ROOT PBENCH_SLICE PBENCH_REBOOT_GUARD_UNIT PBENCH_CGROUP_PARENT "
            "ACT_JOB_LIMITS COMPOSE_OVERLAY AZURE_CONFIG_DIR MINI_ROUTER_IMAGE BOARD_IMAGE BOOTSTRAP_IMAGE SECRET_SERVICE_IMAGE OPENAI_API_KEY_FILE LLM_UPSTREAM_TOKEN").split()
    caller_keys = {"PATH", "USER", "LOGNAME", "LANG", "LC_ALL", "MINI_ROUTER_IMAGE",
                   "BOARD_IMAGE", "BOOTSTRAP_IMAGE", "SECRET_SERVICE_IMAGE"}
    if requirements.upstream:
        caller_keys.add("LLM_UPSTREAM_TOKEN")
    if requirements.direct:
        caller_keys.add("OPENAI_API_KEY_FILE")
    if requirements.azure:
        caller_keys.add("AZURE_CONFIG_DIR")
    caller = {k: os.environ[k] for k in caller_keys if k in os.environ}
    values = subprocess.check_output([str(helpers / "workspace-env"), "sh", "-c",
                                      'export AGENSH_ACTUAL_SOURCE="$(pwd -P)"; exec env -0'],
                                     env=caller | {"AGENSH_CODE_ROOT": str(CODE_ROOT), "AGENSH_SOURCE_ROOT": str(SOURCE),
                                                   "AGENSH_STORAGE_ROOT": str(infra.parent)})
    settings = dict(os.fsdecode(item).split("=", 1) for item in values.split(b"\0") if item)
    if settings.get("AGENSH_ACTUAL_SOURCE") != str(SOURCE):
        raise ValueError(f"workspace-env selected {settings.get('AGENSH_ACTUAL_SOURCE')}, expected {SOURCE}; "
                         "use source-aware helpers, refusing to run another checkout")
    return {k: settings[k] for k in keys if k in settings} | machine | {"PYTHONDONTWRITEBYTECODE": "1"}


def pin_worker_image(ref, env, helpers, kind="copilot"):
    """Resolve one runtime tag once. All subsequent probes use only its immutable ID."""
    def docker(*argv):
        return subprocess.check_output([str(helpers / "in-env"), "docker", *argv],
                                       env=env, text=True, timeout=60).strip()
    image_id = docker("image", "inspect", "--format", "{{.Id}}", ref)
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
        raise ValueError(f"invalid worker image ID: {ref}")
    run = ("run", "--rm", "--network", "none", "--pull", "never", "--entrypoint")
    record = {"image": ref, "image_id": image_id}
    if kind == "copilot":
        output = docker(*run, "/usr/local/bin/copilot-wrapped", image_id, "--no-auto-update", "--version")
        match = re.search(r"^GitHub Copilot CLI (\d+\.\d+\.\d+(?:-[\w.-]+?)?)\.?\s*$", output, re.MULTILINE)
        if not match:
            raise ValueError(f"cannot identify Copilot CLI in {ref}")
        return record | {"copilot_cli_version": match[1]}
    if kind == "codex":
        labels = json.loads(docker("image", "inspect", "--format", "{{json .Config.Labels}}", image_id)) or {}
        expected = {k: labels.get('io.agensh.codex.' + k + '-version') for k in ('cli', 'acp')}
        expr = ('JSON.stringify({cli:require("/opt/codex/node_modules/@openai/codex/package.json").version,'
                'acp:require("/opt/codex/node_modules/@agentclientprotocol/codex-acp/package.json").version})')
        actual = json.loads(docker(*run, '/opt/agentrt/bin/node', image_id, '-p', expr))
        if actual != expected or not all(isinstance(v, str) and v for v in expected.values()):
            raise ValueError(f'Codex image {ref} package versions differ from its build ARG labels')
        return record | actual
    raise ValueError(f'no version probe for worker runtime {kind}')


def pin_profile_images(ef, params, team, pin):
    """Expand all task tags before pinning any of them. Only mutate this launch's private env."""
    tags = worker_runtimes.image_tags(team['workers'], params['AGENT_IMAGE'])
    records = {}
    updates = {}
    for kind, tag in tags.items():
        key = worker_runtimes.image_key(kind)
        if params.get(key) != tag:
            raise ValueError(f'unexpected image reference for {kind}: {params.get(key)!r}')
        records[kind] = pin(tag, kind)
        updates[key] = records[kind]['image_id']
    lines = ef.read_text().splitlines()
    for key, image_id in updates.items():
        lines[lines.index(key + '=' + params[key])] = key + '=' + image_id
    ef.write_text('\n'.join(lines) + '\n')
    params.update(updates)
    return records


def render(task, names, expected, options, env, live_helpers=None):
    profile = names.name
    profiles, generated = Path(options["ENV_DIR"]), Path(options["PBENCH_COMPOSE_DIR"])
    ef = profiles / (".env." + profile)
    params = dict(line.split("=", 1) for line in ef.read_text().splitlines() if line and not line.startswith("#"))
    runtime = None
    if team_config.read_snapshot(params["AGENT_TEAM_SNAPSHOT"]) != expected:
        raise ValueError(f"team snapshot mismatch: {profile}")
    topology_path = options.get("AGENSH_TOPOLOGY_PLAN")
    topology = json.loads(Path(topology_path).read_text()) if topology_path else None
    if live_helpers is not None:
        runtime = pin_profile_images(ef, params, expected,
                                     lambda tag, kind: pin_worker_image(tag, env, live_helpers, kind))
    subprocess.run(["make", "-s", "check-env", "render-pbench-base", f"PROFILE={profile}"],
                   env=env, cwd=SOURCE, check=True)
    base = generated / f"_gen-prod.{profile}.yml"
    if runtime is not None:
        # Freeze the worker and Actions-runner image fields themselves, not just the
        # env file: later Compose environment interpolation must not override a pin.
        text = base.read_text()
        for kind, record in runtime.items():
            expression = worker_runtimes.compose_image_ref(kind)
            if expression not in text:
                raise ValueError(f'missing generated image reference for {kind}')
            text = text.replace(expression, record['image_id'])
        base.write_text(text)
    # The Compose CLI resolves YAML locally. A deliberately nonexistent socket
    # prevents static validation from talking to *any* Docker daemon.
    result = subprocess.run([
        "docker", "compose", "-f", str(base),
        "-f", str(generated / "pbench-overlay.yml"), "-f", str(generated / "machine-overlay.yml"),
        "--project-directory", str(SOURCE / "docker"), "--project-name", names.project,
        "--env-file", str(ef), "config", "--format", "json",
    ], env=env | {"DOCKER_HOST": "unix:///nonexistent/agensh-prepare-only.sock"}, check=True, stdout=subprocess.PIPE)
    config = json.loads(result.stdout)
    routes = worker_runtimes.route_requirements(expected)
    active = set(worker_runtimes.ROUTE_SERVICES.values()).intersection(config["services"])
    if active != routes.gateways:
        raise ValueError(f"model gateway mismatch for {profile}: expected {sorted(routes.gateways)}, got {sorted(active)}")
    workers = {k: v for k, v in config["services"].items() if k.startswith("agent-worker")}
    if len(workers) != len(expected["workers"]):
        raise ValueError(f"wrong number of workers: {profile}")
    if config["services"]["bootstrap"]["environment"]["AGENTS"].split(",") != [w["agent"] for w in expected["workers"]]:
        raise ValueError(f"bootstrap roster mismatch: {profile}")
    for i, w in enumerate(expected["workers"], 1):
        agent = workers[f"agent-worker{i}"]
        if topology:
            prompt = topology["prompts"][topology["roles"][w["agent"]]]
            mounts = [v for v in agent["volumes"] if v["target"] == topologies.AGENT_PROMPT]
            if (len(mounts) != 1 or mounts[0]["type"] != "bind" or not mounts[0].get("read_only")
                    or mounts[0]["source"] != prompt["path"]):
                raise ValueError(f"role prompt mount mismatch: {w['agent']}")
        kind, route = worker_runtimes.selection(w)
        values = agent["environment"]
        model_key = "ANTHROPIC_MODEL" if kind == "copilot" else "WORKER_MODEL"
        router = config["services"][f"mini-router-worker{i}"]["environment"]
        if (values[model_key] != w["model"] or values["AGENT_KIND"] != kind or
            router.get("AGENT_KIND", "copilot") != kind or
            agent["image"] != params[worker_runtimes.image_key(kind)]):
            raise ValueError(f"worker runtime/model/image mismatch: {profile}")
        if route != "legacy":
            if (values["WORKER_ROUTE"] != route or router.get("WORKER_ROUTE") != route or
                values["WORKER_BASE_URL"] != worker_runtimes.route_url(route) or
                (worker_runtimes.engine(w).fixed_title and router.get("ACP_SESSION_TITLE") != w["agent"])):
                raise ValueError(f"worker route mismatch: {profile}")
        elif not w["endpoint"] and values["ANTHROPIC_BASE_URL"] != env["PBENCH_AGENT_BASE_URL"]:
            raise ValueError(f"worker proxy route mismatch: {profile}")
    if config['services']['act-runner']['environment']['GITEA_RUNNER_LABELS'] != 'ubuntu-latest:docker://' + params['AGENT_IMAGE']:
        raise ValueError(f'Actions runner image mismatch: {profile}')
    services = generated / f"{profile}.services"
    services.write_text("".join(f"{name}\n" for name in sorted(config["services"])))
    # Keep unexpanded YAML: the reference bind and experiment clock are set at
    # run time. Seal the validated inputs rather than freezing /dev/null or an empty clock.
    inputs = [base, generated / "pbench-overlay.yml",
              generated / "machine-overlay.yml", services, ef, Path(params["AGENT_TEAM_SNAPSHOT"])]
    if topology:
        inputs.append(Path(topology_path))
        for prompt in topology["prompts"].values():
            path = Path(prompt["path"])
            if hashlib.sha256(path.read_bytes()).hexdigest() != prompt["sha256"]:
                raise ValueError(f"role prompt content mismatch: {path}")
            # Only launch-owned prompt files are frozen; the peer template lives in the checkout.
            if path.is_relative_to(Path(topology_path).parent):
                inputs.append(path)
    (generated / f"{profile}.sha256").write_text("".join(
        f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {os.path.relpath(p, generated)}\n" for p in inputs
    ))
    return ({int(params[k]) for k in ("EDGE_HTTP_PORT", "EDGE_MM_PORT")},
            {ipaddress.ip_network(params["PBENCH_SUBNET_" + k]) for k in ("DEFAULT", "EDGE", "EGRESS")},
            {service["image"] for service in config["services"].values() if "image" in service}
            | {"programbench/" + task.replace("__", "_1776_", 1) + ":" + params["PBENCH_CLEANROOM_TAG"]}, runtime)


def check_live(ports, networks, images, env, helpers):
    # Only on a real launch: check for stale networks or externally occupied ports
    # in the same namespace the launcher will use, before its live model probes.
    def read(*args):
        return subprocess.check_output([str(helpers / "in-env"), *args], env=env, text=True)
    if read("pwd", "-P").strip() != str(SOURCE):
        raise ValueError(f"in-env selected a different checkout (expected {SOURCE})")
    try:
        read("docker", "image", "inspect", "--format", "{{.Id}}", *sorted(images))
    except subprocess.CalledProcessError as exc:
        raise ValueError("Cannot inspect required local images; check the private engine and prepare missing images "
                         "with the documented build/pull commands. Launch does not build or pull.") from exc
    ids = read("docker", "network", "ls", "-q").split()
    if ids:
        existing = read("docker", "network", "inspect", "--format", "{{range .IPAM.Config}}{{println .Subnet}}{{end}}", *ids)
        if any(n.overlaps(ipaddress.ip_network(s)) for n in networks for s in existing.split() if ":" not in s):
            raise ValueError("network slot overlaps an existing Docker network; retry (a new slot will be selected)")
    used = {row.split()[3].rsplit(":", 1)[-1] for row in read("ss", "-H", "-ltn").splitlines()}
    if used.intersection(map(str, ports)):
        raise ValueError("network slot has occupied ports in the private namespace; retry")


def profiled_exit_code(experiment_rc, reports):
    """Only the launcher decides exit policy; durable receipts remain independent."""
    if experiment_rc:
        print(f"Experiment exited {experiment_rc}.", file=sys.stderr)
    for task, r in reports.items():
        if r['complete']:
            continue
        if not r['recording_complete']:
            status = 'recording incomplete'
        elif not r['recording_verified']:
            status = 'recording verification failed'
        elif r['observer_exit_code']:
            status = f"recordings verified; observer exited {r['observer_exit_code']}"
        else:
            status = 'recordings verified; partial measurement coverage'
        print(f"Post-run profiling [{task}]: {status}; experiment exit {experiment_rc}. "
              "See profiling-status.json.", file=sys.stderr)
    return experiment_rc or int(any(not r['complete'] for r in reports.values()))


def main():
    args = cli()
    os.umask(0o077)
    storage = args.storage_root.expanduser().resolve(strict=True)
    infra = storage / ".infra"
    helpers = args.helper_dir.expanduser().resolve(strict=True) if args.helper_dir is not None else infra / 'bin'
    # An explicit helper pair is a deployment contract. Default offline prep only uses workspace-env.
    check_pair = args.helper_dir is not None or not args.prepare_only
    needed_helpers = ('workspace-env', 'in-env') if check_pair else ('workspace-env',)
    for name in needed_helpers:
        if not (helpers / name).is_file() or not os.access(helpers / name, os.X_OK):
            raise ValueError(f'missing executable helper: {helpers / name}')
    team = args.team_config
    # Display only; run identity comes from the resolved workers, not the filename.
    team_label = team.parent.name if team.name == "config.json" else team.stem
    resolved = team_config.load(team)
    profiler_program = None
    if args.profile:
        from worker_profiling import stage, prepare_worker_paths
        expected = {w['agent']: worker_runtimes.engine(w).profiler_provider for w in resolved['workers']}
        profiler_program = stage(infra, set(expected.values()))
    for task in args.task:
        registry = CODE_ROOT / "ProgramBench/src/programbench/data/tasks" / task
        if not (registry / "task.yaml").is_file():
            raise ValueError(f"unknown ProgramBench task: {task}")
        branches = json.loads((registry / "tests.json").read_text())["branches"]
        blobs = storage / "datasets" / task / "tests"
        missing = [b for b, data in branches.items() if not data.get("ignored") and not (blobs / f"{b}.tar.gz").is_file()]
        if missing:
            raise ValueError(f"missing test blobs under {blobs}: {', '.join(missing)}")
    env = machine_env(infra, helpers, worker_runtimes.route_requirements(resolved))
    trajectory_root = trajectory_destination(args.trajectory_dir, storage, env["TRAJ_ROOT"])
    rid = team_config.run_id(resolved)
    root = infra / "launches"
    root.mkdir(exist_ok=True)
    launch = root / rid
    launch.mkdir()  # Never reuse an old profile, even on a run-ID collision.
    topology_path = topologies.prepare(args.topology, [w["agent"] for w in resolved["workers"]], launch)
    print(f"Launch: {launch}", flush=True)
    with network_slot(root) as (base_port, octet):
        options = {
            "AGENT_CONFIG": str(team), "RUN_ID": rid, "HOURS": str(args.minutes / 60),
            "AGENSH_TOPOLOGY_PLAN": str(topology_path),
            "TRAJ_ROOT": str(trajectory_root),
            "TASKS": " ".join(args.task), "PROFILE_SUFFIX": "r-" + hashlib.sha256(rid.encode()).hexdigest()[:16],
            "PORT_BASE": str(base_port), "SUBNET_OCTET": str(octet),
            "ENV_DIR": str(launch / "profiles"), "PBENCH_COMPOSE_DIR": str(launch / "generated"),
            "PBENCH_FROZEN_COMPOSE": "1", "PBENCH_SEED_CACHE": str(infra / "cache/task-seeds"),
        }
        # Only nonsecret settings cross sudo/nsenter via argv. Authentication is in the private profiles.
        prepare = env | options
        subprocess.run(["bash", "scripts/pbench_gen_env.sh"], cwd=SOURCE, env=prepare, check=True)
        generated = Path(options["PBENCH_COMPOSE_DIR"])
        shutil.copyfile(SOURCE / "docker/docker-compose.pbench.yml", generated / "pbench-overlay.yml")
        shutil.copyfile(infra / "config/compose.override.yml", generated / "machine-overlay.yml")
        stores, scopes, runtimes = {}, [], {}
        ports, networks, images = set(), set(), set()
        for task in args.task:
            names = profile_names(task, options['PROFILE_SUFFIX'])
            render_env = prepare
            if profiler_program is not None:
                store = trajectory_root / f'{task}.single-node.{rid}' / 'profiler'
                stores[task] = str(store)
                spec, worker_scopes = prepare_worker_paths(launch, task, names.project,
                                                         resolved['workers'], store, profiler_program, SOURCE)
                scopes.extend(worker_scopes)
                render_env = prepare | {'AGENSH_PROFILE_SPEC': json.dumps(spec)}
            ps, ns, ims, runtime = render(task, names, resolved, options, render_env, None if args.prepare_only else helpers)
            if runtime is not None:
                runtimes[task] = runtime
            if ports & ps or any(a.overlaps(b) for a in ns for b in networks):
                raise ValueError("generated tasks have overlapping ports or subnets")
            ports.update(ps)
            networks.update(ns)
            images.update(ims)
        codex_images = {c['image']: {k:c[k] for k in ('image_id','cli','acp')}
                        for kinds in runtimes.values() if (c := kinds.get('codex'))}
        provenance = {"run_id": rid, "tasks": args.task, "minutes": args.minutes, "storage_root": str(storage)}
        (launch / "launch.json").write_text(json.dumps({
            **provenance, "team": team_label, "topology": args.topology,
            **({"trajectory_dir": str(trajectory_root)} if args.trajectory_dir is not None else {}),
            **({"codex_images": codex_images} if codex_images else {}),
            **({"profiler": stores} if args.profile else {}),
            "profile_suffix": options["PROFILE_SUFFIX"], "ports": sorted(ports),
            "networks": sorted(map(str, networks)), "prepare_only": args.prepare_only,
        }, indent=2) + "\n")
        if args.prepare_only:
            print("Prepared and validated. No engine, containers, model requests, or evaluation.")
            return 0
        env.pop("LLM_UPSTREAM_TOKEN", None)
        check_live(ports, networks, images, env, helpers)
        for task, records in runtimes.items():
            # Keep the original receipt format for existing Copilot-only consumers.
            runtime = records['copilot'] if len(records) == 1 else {
                'version': 2, 'runtimes': records, 'actions_runner': 'copilot',
                'workers': {w['agent']: worker_runtimes.selection(w)[0] for w in resolved['workers']},
            }
            trajectory = trajectory_root / f'{task}.single-node.{rid}'
            trajectory.mkdir(mode=0o700, parents=True, exist_ok=False)
            shutil.copyfile(topology_path, trajectory / "topology.json")
            if task in stores:
                Path(stores[task]).mkdir(mode=0o700)
            if args.trajectory_dir is not None:
                # Offline analysis cannot infer the budget or storage disk from an arbitrary path.
                with (trajectory / "launch.json").open("x") as f:
                    json.dump(provenance, f, indent=2)
                    f.write("\n")
            with (trajectory / "worker-runtime.json").open("x") as f:
                json.dump(runtime, f, indent=2)
                f.write("\n")
        command = [str(helpers/'in-env'), 'env', *[f'{k}={v}' for k,v in options.items()],
                   'bash', str(SOURCE / 'scripts/launch_single_node.sh')]
        try:
            if not args.profile:
                return subprocess.call(command, env=env, cwd=SOURCE)
            from worker_profiling import observers, report_measurements
            with observers(profiler_program, scopes, launch, env) as manager:
                rc = subprocess.call(command, env=env, cwd=SOURCE)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            sys.exit(f"Experiment/observer execution failed: {exc}")
        try:
            reports = report_measurements(stores, expected, rc, manager.returncode,
                                          profiler_program / "worker/agent-profiler")
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            print(f"Post-run profiling verification failed: {exc}; experiment exit {rc}", file=sys.stderr)
            return rc or 1
        return profiled_exit_code(rc, reports)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Launch preparation failed: {exc}")
