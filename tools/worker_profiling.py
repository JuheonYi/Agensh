"""Optional launch-time worker profiling; no model, router or scoring changes."""

from collections import Counter
import contextlib
import sys
import select
import re
import hashlib
import fcntl
import json
from pathlib import Path
import shutil
import subprocess
import tempfile

PROGRAM = "/opt/agensh-profiler"


def stage(infra, providers):
    """Consume only the profiler-owned, versioned bundle; never generate native hooks."""
    source = infra / "tools/worker-profiler"
    try:
        raw = (source / "manifest.json").read_bytes()
    except FileNotFoundError as e:
        raise ValueError(
            f"--profile requires a provisioned worker bundle: {source}"
        ) from e
    manifest = json.loads(raw)
    files = manifest.get("files", {})
    required = {
        "worker/agent-profiler",
        "host/worker-observer",
        "host/observer_manager.py",
    }
    if manifest.get("version") != 4:
        raise ValueError("incompatible worker profiler bundle; build the current v4 bundle")
    if not isinstance(files, dict) or not required.issubset(files):
        raise ValueError("incomplete worker profiler bundle")
    supported = {"codex"}
    if {"worker/plugin/hooks.json", "worker/plugin/.github/plugin/plugin.json"}.issubset(files):
        supported.add("copilot-cli")
    if missing := providers - supported:
        raise ValueError("worker profiler bundle does not support: " + ", ".join(sorted(missing)))
    cache = infra / "cache/worker-profiler"
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = hashlib.sha256(raw).hexdigest()
    dest = cache / key
    for name in files:
        rel = Path(name)
        if (
            rel.is_absolute()
            or ".." in rel.parts
            or rel.parts[:1] not in (("worker",), ("host",))
        ):
            raise ValueError("invalid profiler bundle path")
    with (cache / (key + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if dest.exists():
            for name, checksum in files.items():
                cached = dest / name
                if not cached.is_file() or cached.resolve() != dest.resolve() / name:
                    raise ValueError(f"invalid cached profiler artifact: {name}")
                with cached.open("rb") as f:
                    if hashlib.file_digest(f, "sha256").hexdigest() != checksum:
                        raise ValueError(
                            f"cached profiler bundle checksum mismatch: {name}"
                        )
        else:
            with tempfile.TemporaryDirectory(dir=cache) as tmp:
                build = Path(tmp) / "bundle"
                for name, checksum in files.items():
                    rel = Path(name)
                    src = source / rel
                    if not src.is_file() or src.resolve() != source.resolve() / rel:
                        raise ValueError(f"invalid bundle artifact: {name}")
                    out = build / name
                    out.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(src, out)
                    with out.open("rb") as f:
                        if hashlib.file_digest(f, "sha256").hexdigest() != checksum:
                            raise ValueError(
                                f"profiler bundle checksum mismatch: {name}"
                            )
                    out.chmod(
                        0o555
                        if name in ("worker/agent-profiler", "host/worker-observer")
                        else 0o444
                    )
                for d in (build, *build.rglob("*")):
                    if d.is_dir():
                        d.chmod(0o755)
                build.rename(dest)
    return dest


@contextlib.contextmanager
def observers(program, specs, launch, env):
    """Provision the run's approved endpoints. The manager owns no model sessions."""
    path = launch / "observer-scopes.json"
    path.write_text(json.dumps(specs, indent=2) + "\n")
    # This host adapter must never receive model credentials or inspect model traffic.
    proc = subprocess.Popen(
        [sys.executable, "-B", program / "host/observer_manager.py", path],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        env={
            k: env[k]
            for k in ("PATH", "DOCKER_HOST", "DOCKER_CONFIG", "HOME")
            if k in env
        },
    )
    try:
        if (
            not select.select([proc.stdout], [], [], 60)[0]
            or proc.stdout.readline() != b"ready\n"
        ):
            raise ValueError(
                "worker observer manager did not provision the approved endpoints"
            )
        yield proc
    finally:
        proc.stdin.close()
        proc.stdout.close()
        try:
            proc.wait(timeout=45)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def verify_segment(binary, store, ref):
    p = subprocess.run(
        [binary, "_verify-worker-segment", store, ref["provider"], ref["session"], ref["segment"]],
        capture_output=True, text=True, timeout=300, check=False,
    )
    if p.returncode:
        raise ValueError(p.stderr.strip()[:500] or "recording verification failed")
    report = json.loads(p.stdout)
    if not isinstance(report, dict) or not isinstance(report.get("complete"), bool):
        raise ValueError("invalid coverage report")
    return report


def _read_boot(boot, worker, provider, store, binary, claims):
    try:
        record = json.loads(boot.with_name("profiler.json").read_text())
        if not isinstance(record, dict) or record.get("status") not in ("complete", "incomplete", "pending"):
            raise ValueError("invalid receipt")
    except (OSError, ValueError):
        record = {"status": "incomplete", "reason": "missing or unreadable profiler receipt"}
    checks = []
    refs = record.get("recordings")
    for ref in refs if isinstance(refs, list) else ():
        check = {"complete": False}
        checks.append(check)
        try:
            if (not isinstance(ref, dict) or set(ref) != {"provider", "session", "segment"}
                    or not all(isinstance(value, str) and value for value in ref.values())):
                raise ValueError("malformed recording reference")
            if ref["provider"] != provider:
                raise ValueError(f"expected {provider} recording, got {ref['provider']}")
            session = (ref["provider"], ref["session"])
            claims.setdefault(session, []).append((worker, ref["segment"], check))
            check.update(verify_segment(binary, store, ref))
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            check.update(complete=False, error=str(error))
    if not checks or record.get("completed_connections") != len(checks):
        record["coverage_error"] = "missing or inconsistent finalized recording references"
    return {**record, "boot": boot.parent.name, "coverage": checks}


def _check_ownership(claims):
    # Reconnects can add segments to the SAME worker's DB; neither its DB
    # nor a segment may be claimed by an unrelated worker or second boot.
    for rows in claims.values():
        workers = {w for w, _, _ in rows}
        counts = Counter(segment for _, segment, _ in rows)
        for _, segment, check in rows:
            if len(workers) > 1:
                check.update(complete=False, error="session claimed by multiple workers")
            elif counts[segment] > 1:
                check.update(complete=False, error="duplicate segment claim")


def report_measurements(stores, expected, experiment_rc, manager_rc, binary):
    reports = {}
    for task, store in stores.items():
        trajectory = Path(store).parent
        claims = {}
        results = {}
        for worker, provider in expected.items():
            directory = trajectory / "data-root/agents" / worker / "shutdown"
            results[worker] = [_read_boot(boot, worker, provider, store, binary, claims)
                               for boot in sorted(directory.glob("*/manifest.json"))]
        _check_ownership(claims)
        recording_complete = all(rows and all(r["status"] == "complete" for r in rows)
                                 for rows in results.values())
        recording_verified = recording_complete and all(
            not r.get("coverage_error") and all("error" not in check for check in r["coverage"])
            for rows in results.values() for r in rows)
        full_coverage = recording_verified and all(
            check["complete"] for boots in results.values() for boot in boots for check in boot["coverage"])
        reports[task] = {
            "experiment_exit_code": experiment_rc, "observer_exit_code": manager_rc,
            "workers": results, "recording_complete": recording_complete,
            "recording_verified": recording_verified, "complete": manager_rc == 0 and full_coverage,
        }
        report = trajectory / "profiling-status.json"
        tmp = report.with_suffix(".tmp")
        tmp.write_text(json.dumps(reports[task], indent=2) + "\n")
        tmp.replace(report)
    return reports


def prepare_worker_paths(launch, task, suffix, workers, store, program, source):
    short = re.sub(r"[^a-z0-9-]", "", task.split("__", 1)[-1].split(".", 1)[0])
    project = f"omcgitea-pbench-single-node-{short}-{suffix}"
    controls = launch / "profiler-control" / task
    endpoints = launch / "observer" / task
    scopes = []
    for i, worker in enumerate(workers, 1):
        endpoint = endpoints / worker["agent"]
        endpoint.mkdir(mode=0o700, parents=True)
        (controls / worker["agent"]).mkdir(mode=0o700, parents=True)
        scopes.append(
            {
                "project": project,
                "service": f"agent-worker{i}",
                "endpoint": str(endpoint),
            }
        )
    return {
        "task": task,
        "run_id": launch.name,
        "program": str(program / "worker"),
        "module": str(source / "agent/profiling.py"),
        "control": str(controls),
        "endpoints": str(endpoints),
        "store": str(store),
    }, scopes


def worker_block(block, spec, worker, index, count):
    label = (
        f"{spec['task']} · w{index:02}/{count} · {worker['model']} · {spec['run_id']}"
    )
    env = "      AGENSH_PROFILE_NAME: " + json.dumps(label, ensure_ascii=False) + "\n"
    # The parent prepared the path names; no substitution into shell commands.
    mounts = [
        (spec["program"], PROGRAM + ":ro"),
        (spec["module"], "/opt/omcgitea/profiling.py:ro"),
        (Path(spec["endpoints"]) / worker["agent"], "/run/profiler-io:ro"),
        (spec["store"], "/profiler"),
        (Path(spec["control"]) / worker["agent"], "/opt/profiler-home"),
    ]
    return block.replace(
        "    volumes:\n",
        env
        + "    volumes:\n"
        + "".join(
            "      - " + json.dumps(f"{path}:{target}") + "\n"
            for path, target in mounts
        ),
        1,
    )
