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
    from . import team_config
else:
    import team_config

SOURCE = Path(__file__).resolve().parents[1]
CODE_ROOT = SOURCE.parent


def cli():
    p = argparse.ArgumentParser(prog="launch_single_node.sh", description=__doc__)
    p.add_argument("--storage-root", required=True, type=Path,
                   help="Provisioned storage directory containing datasets/, runs/ and .infra/ (not the code checkout)")
    p.add_argument("--team", required=True, help="Agensh/config/teams/<name>/config.json")
    p.add_argument("--task", required=True, action="append", help="ProgramBench instance ID (repeatable)")
    p.add_argument("--minutes", required=True, type=int, help="Inference budget per task")
    p.add_argument("--profile", action="store_true", help="Record the Copilot workers of each task in its trajectory/profiler directory")
    p.add_argument("--prepare-only", action="store_true",
                   help="Generate private files and validate Compose locally; no containers, model calls or evaluation")
    a = p.parse_args()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", a.team) or a.minutes < 1:
        p.error("expected a team name and a positive integer minute budget")
    if len(set(a.task)) != len(a.task) or any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", t) for t in a.task):
        p.error("invalid or duplicate task ID")
    return a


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
        yield 35000 + n * 256, 80 + n


def machine_env(infra):
    machine = json.loads((infra / "config/launch.json").read_text())
    if set(machine) != {"AGENT_IMAGE_TAG", "LLM_UPSTREAM", "PBENCH_AGENT_BASE_URL"} or not all(
        isinstance(v, str) and v and not any(c.isspace() for c in v) for v in machine.values()
    ):
        raise ValueError("invalid .infra/config/launch.json")
    # Do not let unrelated shell/Compose/Make options override a frozen profile.
    keys = ("PATH HOME USER LOGNAME LANG LC_ALL AGENSH_CODE_ROOT AGENSH_STORAGE_ROOT DOCKER_HOST DOCKER_CONFIG UV_CACHE_DIR UV_PYTHON_INSTALL_DIR "
            "UV_PROJECT_ENVIRONMENT HF_HOME PIP_CACHE_DIR TMPDIR PROGRAMBENCH_REPO PROGRAMBENCH_BLOB_DIR "
            "DATA_ROOT PBENCH_OUTPUT_DIR TRAJ_ROOT PBENCH_SLICE PBENCH_REBOOT_GUARD_UNIT PBENCH_CGROUP_PARENT "
            "ACT_JOB_LIMITS COMPOSE_OVERLAY AZURE_CONFIG_DIR LLM_UPSTREAM_TOKEN").split()
    caller = {k: os.environ[k] for k in ("PATH", "USER", "LOGNAME", "LANG", "LC_ALL",
                                          "AZURE_CONFIG_DIR", "LLM_UPSTREAM_TOKEN") if k in os.environ}
    values = subprocess.check_output([str(infra / "bin/workspace-env"), "env", "-0"],
                                     env=caller | {"AGENSH_CODE_ROOT": str(CODE_ROOT)})
    settings = dict(os.fsdecode(item).split("=", 1) for item in values.split(b"\0") if item)
    return {k: settings[k] for k in keys if k in settings} | machine | {"PYTHONDONTWRITEBYTECODE": "1"}


def pin_worker_image(ref, env, infra):
    """Resolve the tag once; inspect and launch the same immutable worker bytes."""
    def docker(*argv):
        return subprocess.check_output([str(infra / "bin/in-env"), "docker", *argv],
                                       env=env, text=True, timeout=60).strip()
    image_id = docker("image", "inspect", "--format", "{{.Id}}", ref)
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
        raise ValueError(f"invalid worker image ID: {ref}")
    output = docker("run", "--rm", "--network", "none", "--pull", "never",
                    "--entrypoint", "/usr/local/bin/copilot-wrapped", image_id, "--no-auto-update", "--version")
    match = re.search(r"^GitHub Copilot CLI (\d+\.\d+\.\d+(?:-[\w.-]+?)?)\.?\s*$", output, re.MULTILINE)
    if not match:
        raise ValueError(f"cannot identify Copilot CLI in {ref}")
    return {"image": ref, "image_id": image_id, "copilot_cli_version": match[1]}


def render(task, expected, options, env, live_infra=None):
    short = re.sub(r"[^a-z0-9-]", "", task.split("__", 1)[-1].split(".", 1)[0])
    profile = f"pbench-single-node-{short}-{options['PROFILE_SUFFIX']}"
    profiles, generated = Path(options["ENV_DIR"]), Path(options["PBENCH_COMPOSE_DIR"])
    ef = profiles / (".env." + profile)
    params = dict(line.split("=", 1) for line in ef.read_text().splitlines() if line and not line.startswith("#"))
    runtime = None
    if live_infra is not None:
        runtime = pin_worker_image(params["AGENT_IMAGE"], env, live_infra)
        lines = ef.read_text().splitlines()
        i = lines.index("AGENT_IMAGE=" + params["AGENT_IMAGE"])
        params["AGENT_IMAGE"] = runtime["image_id"]
        lines[i] = "AGENT_IMAGE=" + params["AGENT_IMAGE"]
        ef.write_text("\n".join(lines) + "\n")
    if team_config.read_snapshot(params["AGENT_TEAM_SNAPSHOT"]) != expected:
        raise ValueError(f"team snapshot mismatch: {profile}")
    subprocess.run(["make", "-s", "check-env", "render-pbench-base", f"PROFILE={profile}"],
                   env=env, cwd=SOURCE, check=True)
    # The Compose CLI resolves YAML locally. A deliberately nonexistent socket
    # prevents static validation from talking to *any* Docker daemon.
    result = subprocess.run([
        "docker", "compose", "-f", str(generated / f"_gen-prod.{profile}.yml"),
        "-f", str(generated / "pbench-overlay.yml"), "-f", str(generated / "machine-overlay.yml"),
        "--project-directory", str(SOURCE / "docker"), "--project-name", f"omcgitea-{profile}",
        "--env-file", str(ef), "config", "--format", "json",
    ], env=env | {"DOCKER_HOST": "unix:///nonexistent/agensh-prepare-only.sock"}, check=True, stdout=subprocess.PIPE)
    config = json.loads(result.stdout)
    workers = {k: v for k, v in config["services"].items() if k.startswith("agent-worker")}
    if len(workers) != len(expected["workers"]):
        raise ValueError(f"wrong number of workers: {profile}")
    if config["services"]["bootstrap"]["environment"]["AGENTS"].split(",") != [w["agent"] for w in expected["workers"]]:
        raise ValueError(f"bootstrap roster mismatch: {profile}")
    for i, w in enumerate(expected["workers"], 1):
        agent = workers[f"agent-worker{i}"]
        if agent["environment"]["ANTHROPIC_MODEL"] != w["model"] or agent["image"] != params["AGENT_IMAGE"]:
            raise ValueError(f"worker model/image mismatch: {profile}")
        if not w["endpoint"] and agent["environment"]["ANTHROPIC_BASE_URL"] != env["PBENCH_AGENT_BASE_URL"]:
            raise ValueError(f"worker proxy route mismatch: {profile}")
    services = generated / f"{profile}.services"
    services.write_text("".join(f"{name}\n" for name in sorted(config["services"])))
    # Keep unexpanded YAML: the reference bind and experiment clock are set at
    # run time. Seal the validated inputs rather than freezing /dev/null or an empty clock.
    inputs = [generated / f"_gen-prod.{profile}.yml", generated / "pbench-overlay.yml",
              generated / "machine-overlay.yml", services, ef, Path(params["AGENT_TEAM_SNAPSHOT"])]
    (generated / f"{profile}.sha256").write_text("".join(
        f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {os.path.relpath(p, generated)}\n" for p in inputs
    ))
    return ({int(params[k]) for k in ("EDGE_HTTP_PORT", "EDGE_MM_PORT")},
            {ipaddress.ip_network(params["PBENCH_SUBNET_" + k]) for k in ("DEFAULT", "EDGE", "EGRESS")},
            {service["image"] for service in config["services"].values() if "image" in service}
            | {"programbench/" + task.replace("__", "_1776_", 1) + ":" + params["PBENCH_CLEANROOM_TAG"]}, runtime)


def check_live(ports, networks, images, env, infra):
    # Only on a real launch: check for stale networks or externally occupied ports
    # in the same namespace the launcher will use, before its live model probes.
    def read(*args):
        return subprocess.check_output([str(infra / "bin/in-env"), *args], env=env, text=True)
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


def main():
    args = cli()
    os.umask(0o077)
    storage = args.storage_root.expanduser().resolve(strict=True)
    infra = storage / ".infra"
    if not (infra / "bin/workspace-env").is_file():
        raise ValueError(f"not a provisioned --storage-root: {storage} (missing .infra/bin/workspace-env)")
    team = SOURCE / "config/teams" / args.team / "config.json"
    if not team.is_file():
        raise ValueError(f"unknown team: {team}")
    resolved = team_config.load(team)
    for task in args.task:
        registry = CODE_ROOT / "ProgramBench/src/programbench/data/tasks" / task
        if not (registry / "task.yaml").is_file():
            raise ValueError(f"unknown ProgramBench task: {task}")
        branches = json.loads((registry / "tests.json").read_text())["branches"]
        blobs = storage / "datasets" / task / "tests"
        missing = [b for b, data in branches.items() if not data.get("ignored") and not (blobs / f"{b}.tar.gz").is_file()]
        if missing:
            raise ValueError(f"missing test blobs under {blobs}: {', '.join(missing)}")
    env = machine_env(infra)
    rid = team_config.run_id(resolved)
    root = infra / "launches"
    root.mkdir(exist_ok=True)
    launch = root / rid
    launch.mkdir()  # Never reuse an old profile, even on a run-ID collision.
    print(f"Launch: {launch}", flush=True)
    with network_slot(root) as (base_port, octet):
        options = {
            "AGENT_CONFIG": str(team), "RUN_ID": rid, "HOURS": str(args.minutes / 60),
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
        profiler_program = None
        if args.profile:
            from worker_profiling import stage, prepare_worker_paths
            profiler_program = stage(infra)
        stores, scopes, runtimes = {}, [], {}
        ports, networks, images = set(), set(), set()
        for task in args.task:
            render_env = prepare
            if profiler_program is not None:
                store = Path(env['TRAJ_ROOT']) / f'{task}.single-node.{rid}' / 'profiler'
                stores[task] = str(store)
                spec, worker_scopes = prepare_worker_paths(launch, task, options['PROFILE_SUFFIX'],
                                                         resolved['workers'], store, profiler_program, SOURCE)
                scopes.extend(worker_scopes)
                render_env = prepare | {'AGENSH_PROFILE_SPEC': json.dumps(spec)}
            ps, ns, ims, runtime = render(task, resolved, options, render_env, None if args.prepare_only else infra)
            if runtime is not None:
                runtimes[task] = runtime
            if ports & ps or any(a.overlaps(b) for a in ns for b in networks):
                raise ValueError("generated tasks have overlapping ports or subnets")
            ports.update(ps)
            networks.update(ns)
            images.update(ims)
        (launch / "launch.json").write_text(json.dumps({
            "run_id": rid, "team": args.team, "tasks": args.task, "minutes": args.minutes,
            "storage_root": str(storage),
            **({"profiler": stores} if args.profile else {}),
            "profile_suffix": options["PROFILE_SUFFIX"], "ports": sorted(ports),
            "networks": sorted(map(str, networks)), "prepare_only": args.prepare_only,
        }, indent=2) + "\n")
        if args.prepare_only:
            print("Prepared and validated. No engine, containers, model requests, or evaluation.")
            return 0
        env.pop("LLM_UPSTREAM_TOKEN", None)
        check_live(ports, networks, images, env, infra)
        for store in stores.values():
            Path(store).mkdir(mode=0o700, parents=True, exist_ok=False)
        for task, runtime in runtimes.items():
            trajectory = Path(env['TRAJ_ROOT']) / f'{task}.single-node.{rid}'
            trajectory.mkdir(parents=True, exist_ok=True)
            with (trajectory / "worker-runtime.json").open("x") as f:
                json.dump(runtime, f, indent=2)
                f.write("\n")
        command = [str(infra/'bin/in-env'), 'env', *[f'{k}={v}' for k,v in options.items()],
                   'bash', 'scripts/launch_single_node.sh']
        if not args.profile:
            return subprocess.call(command, env=env, cwd=SOURCE)
        from worker_profiling import observers, report_measurements
        with observers(profiler_program, scopes, launch, env) as manager:
            rc = subprocess.call(command, env=env, cwd=SOURCE)
        report_measurements(stores, [w['agent'] for w in resolved['workers']], rc, manager.returncode,
                            profiler_program / "worker/agent-profiler")
        return rc


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Launch preparation failed: {exc}")
