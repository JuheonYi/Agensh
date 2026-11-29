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
    from . import team_config, worker_runtimes
else:
    import team_config, worker_runtimes

SOURCE = Path(__file__).resolve().parents[1]
CODE_ROOT = SOURCE.parent


def cli():
    p = argparse.ArgumentParser(prog="launch_single_node.sh", description=__doc__)
    p.add_argument("--storage-root", required=True, type=Path,
                   help="Provisioned storage directory containing datasets/, runs/ and .infra/ (not the code checkout)")
    p.add_argument("--helper-dir", type=Path, help="Trusted directory containing workspace-env and in-env (default: STORAGE/.infra/bin)")
    p.add_argument("--team", required=True, help="Agensh/config/teams/<name>/config.json")
    p.add_argument("--task", required=True, action="append", help="ProgramBench instance ID (repeatable)")
    p.add_argument("--minutes", required=True, type=int, help="Inference budget per task")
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


def render(task, expected, options, env):
    short = re.sub(r"[^a-z0-9-]", "", task.split("__", 1)[-1].split(".", 1)[0])
    profile = f"pbench-single-node-{short}-{options['PROFILE_SUFFIX']}"
    profiles, generated = Path(options["ENV_DIR"]), Path(options["PBENCH_COMPOSE_DIR"])
    ef = profiles / (".env." + profile)
    params = dict(line.split("=", 1) for line in ef.read_text().splitlines() if line and not line.startswith("#"))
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
        kind, route = worker_runtimes.selection(w)
        values = agent["environment"]
        model_key = "ANTHROPIC_MODEL" if kind == "copilot" else "WORKER_MODEL"
        router = config["services"][f"mini-router-worker{i}"]["environment"]
        if (values[model_key] != w["model"] or values["AGENT_KIND"] != kind or
            router.get("AGENT_KIND", "copilot") != kind or
            agent["image"] != worker_runtimes.engine(w).image(params["AGENT_IMAGE"])):
            raise ValueError(f"worker runtime/model/image mismatch: {profile}")
        if route != "legacy":
            if (values["WORKER_ROUTE"] != route or router.get("WORKER_ROUTE") != route or
                values["WORKER_BASE_URL"] != worker_runtimes.route_url(route) or
                (worker_runtimes.engine(w).fixed_title and router.get("ACP_SESSION_TITLE") != w["agent"])):
                raise ValueError(f"worker route mismatch: {profile}")
        elif not w["endpoint"] and values["ANTHROPIC_BASE_URL"] != env["PBENCH_AGENT_BASE_URL"]:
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
            | {"programbench/" + task.replace("__", "_1776_", 1) + ":" + params["PBENCH_CLEANROOM_TAG"]},
            {workers[f"agent-worker{i}"]["image"] for i, w in enumerate(expected["workers"], 1)
             if w.get("runtime") == "codex"})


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


def installed_codex_versions(images, run):
    report = {}
    for tag in sorted(images):
        image = json.loads(run('docker', 'image', 'inspect', tag))[0]
        labels = image['Config'].get('Labels') or {}
        expected = {k: labels.get('io.agensh.codex.' + k + '-version') for k in ('cli', 'acp')}
        # Inspect the immutable ID, without a model, token, mounts, or network.
        expr = 'JSON.stringify({cli:require("/opt/codex/node_modules/@openai/codex/package.json").version,' \
               'acp:require("/opt/codex/node_modules/@agentclientprotocol/codex-acp/package.json").version})'
        actual = json.loads(run('docker', 'run', '--pull', 'never', '--rm', '--network', 'none',
                                '--entrypoint', '/opt/agentrt/bin/node', image['Id'], '-p', expr))
        if actual != expected or not all(isinstance(v, str) and v for v in expected.values()):
            raise ValueError(f'Codex image {tag} package versions differ from its build ARG labels')
        report[tag] = {'image_id': image['Id'], **actual}
    return report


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
    env = machine_env(infra, helpers, worker_runtimes.route_requirements(resolved))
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
        ports, networks, images, codex_images = set(), set(), set(), set()
        for task in args.task:
            ps, ns, ims, codex = render(task, resolved, options, prepare)
            if ports & ps or any(a.overlaps(b) for a in ns for b in networks):
                raise ValueError("generated tasks have overlapping ports or subnets")
            ports.update(ps)
            networks.update(ns)
            images.update(ims)
            codex_images.update(codex)
        (launch / "launch.json").write_text(json.dumps({
            "run_id": rid, "team": args.team, "tasks": args.task, "minutes": args.minutes,
            "storage_root": str(storage),
            "profile_suffix": options["PROFILE_SUFFIX"], "ports": sorted(ports),
            "networks": sorted(map(str, networks)), "prepare_only": args.prepare_only,
        }, indent=2) + "\n")
        if args.prepare_only:
            print("Prepared and validated. No engine, containers, model requests, or evaluation.")
            return 0
        env.pop("LLM_UPSTREAM_TOKEN", None)
        check_live(ports, networks, images, env, helpers)
        if codex_images:
            manifest = launch / "launch.json"
            data = json.loads(manifest.read_text())
            data["codex_images"] = installed_codex_versions(codex_images, lambda *args: subprocess.check_output(
                [str(helpers / "in-env"), *args], env=env, text=True))
            manifest.write_text(json.dumps(data, indent=2) + "\n")
        return subprocess.call([str(helpers / "in-env"), "env", *[f"{k}={v}" for k, v in options.items()],
                                "bash", str(SOURCE / "scripts/launch_single_node.sh")], env=env, cwd=SOURCE)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Launch preparation failed: {exc}")
