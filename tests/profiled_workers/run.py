"""Opt-in two-container integration test. Requires the private engine and its normal sudo permissions."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

if len(sys.argv) not in (2, 4):
    sys.exit("usage: run.py PROVISIONED_STORAGE_ROOT [CANDIDATE_IMAGE CANDIDATE_BUNDLE]")
v = Path(__file__).resolve().parent
src = v.parents[1]
st = Path(sys.argv[1]).resolve(strict=True)
docker = ["docker", "-H", "unix://" + str(st / ".infra/runtime/docker.sock")]
assert subprocess.check_output(
    docker + ["info", "--format", "{{.DockerRootDir}}"], text=True
).strip() == str(st / ".infra/docker")
tmp = Path(tempfile.mkdtemp(prefix="worker-placement.", dir=st / ".infra/tmp"))
(tmp / "data").mkdir()
fixture = tmp / "fixture"
(fixture / "plugin/.github/plugin").mkdir(parents=True)
(fixture / "plugin/.github/plugin/plugin.json").write_text(
    json.dumps(
        {
            "name": "test-workload",
            "version": "1.0.0",
            "description": "Controlled I/O oracle",
            "hooks": "hooks.json",
        }
    )
)
(fixture / "plugin/hooks.json").write_text(
    json.dumps(
        {
            "version": 1,
            "hooks": {
                "userPromptSubmitted": [
                    {
                        "type": "command",
                        "bash": "python3 -B /fixture/io_child.py",
                        "timeoutSec": 85,
                    }
                ]
            },
        }
    )
)
shutil.copyfile(v / "io_child.py", fixture / "io_child.py")
for f in (fixture, *fixture.rglob("*")):
    f.chmod(0o755 if f.is_dir() else 0o444)
sys.path.insert(0, str(src / "tools"))
from worker_profiling import stage

image = (sys.argv[2] if len(sys.argv) == 4 else "omcgitea-agent-pandoc:" +
         json.loads((st / ".infra/config/launch.json").read_text())["AGENT_IMAGE_TAG"])
image = subprocess.check_output(docker + ["image", "inspect", "--format", "{{.Id}}", image], text=True).strip()
bundle = Path(sys.argv[3]).resolve(strict=True) if len(sys.argv) == 4 else stage(st / ".infra", {"copilot-cli"})
project = "scope-" + tmp.name.split(".")[-1].lower()
specs = []
ps = {}
mgr = None
for w in "AB":
    ep = tmp / ("endpoint-" + w)
    ep.mkdir()
    scratch = tmp / ("scratch-" + w)
    scratch.mkdir()
    scratch.chmod(0o777)
    subprocess.run(["sudo", "-n", "chown", "10000:10000", scratch], check=True)
    specs.append(
        {"project": project, "service": "agent-worker" + w, "endpoint": str(ep)}
    )
spec = tmp / "spec.json"
spec.write_text(json.dumps(specs))


def wait_file(f):
    until = time.monotonic() + 66
    while not f.is_file():
        if any(p.poll() not in (0, None) for p in ps.values()):
            raise ValueError("worker exited early")
        if time.monotonic() > until:
            raise RuntimeError("timed out: " + str(f))
        time.sleep(0.1)


try:
    mgr = subprocess.Popen(
        [sys.executable, "-B", bundle / "host/observer_manager.py", spec],
        env=dict(os.environ, DOCKER_HOST=docker[2]),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=(tmp / "manager.log").open("w"),
    )
    assert mgr.stdout.readline() == b"ready\n"
    for w, s in zip("AB", specs):
        argv = [
            "run",
            "--rm",
            "-i",
            "--name",
            project + "-" + w.lower(),
            "--init",
            "--pull",
            "never",
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--cap-add",
            "CHOWN",
            "--cap-add",
            "SETUID",
            "--cap-add",
            "SETGID",
            "--cap-add",
            "KILL",
            "--cap-add",
            "DAC_OVERRIDE",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            "180",
            "--memory",
            "1600m",
            "--cpus",
            "2",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,mode=1777,size=30m",
            "--tmpfs",
            "/opt/data:rw,exec,nosuid,nodev,size=700m",
            "--tmpfs",
            "/opt/profiler-home:rw,nosuid,nodev,size=32m",
            "--tmpfs",
            "/work:rw,nosuid,nodev,size=20m",
            "--label",
            "com.docker.compose.project=" + project,
            "--label",
            "com.docker.compose.service=" + s["service"],
        ]
        for source, dest, ro in [
            (tmp / "data", "/profiler", False),
            (bundle / "worker", "/opt/agensh-profiler", True),
            (src / "agent", "/opt/omcgitea", True),
            (s["endpoint"], "/run/profiler-io", True),
            (fixture, "/fixture", True),
            (tmp / ("scratch-" + w), "/scratch", False),
        ]:
            argv += [
                "--mount",
                f"type=bind,src={source},dst={dest}" + (",readonly" if ro else ""),
            ]
        ps[w] = subprocess.Popen(
            docker
            + argv
            + [
                "--env",
                "AGENSH_PROFILE_NAME=" + w,
                "--entrypoint",
                "python3",
                image,
                "-B",
                "-",
            ],
            stdin=(v / "worker.py").open(),
            stdout=(tmp / (w + ".log")).open("w"),
            stderr=subprocess.STDOUT,
        )
    for w in "AB":
        wait_file(tmp / ("scratch-" + w) / "ready-two")
    # An authorized peer cannot query an invented PID lifetime or the other worker's namespace.
    guest = """import json,socket,os
from pathlib import Path
for metric,op in [('disk','snapshot'),('network','network_snapshot')]:
 s=socket.socket(socket.AF_UNIX);s.settimeout(4);s.connect('/run/profiler-io/'+metric+'.sock');r=s.makefile('rwb',buffering=0);id={'pid':os.getpid(),'boot':Path('/proc/sys/kernel/random/boot_id').read_text().strip(),'host':'fixture','start':os.readlink('/proc/self/ns/pid')+':0'};r.write((json.dumps({'version':1,'operation':op,'client':'negative-control','targets':[id],'interval_seconds':1})+'\\n').encode());resp=json.loads(r.readline());rows=resp.get('counters',resp.get('network_counters',[]));assert len(rows)==1 and rows[0].get('unavailable') and resp['status'].startswith('unavailable'),resp;s.close()
"""
    subprocess.run(
        docker
        + [
            "exec",
            "--user",
            "10000:10000",
            project + "-a",
            "python3",
            "-B",
            "-c",
            guest,
        ],
        check=True,
    )
    foreign = r"""import socket
for metric in ('disk','network'):
 s=socket.socket(socket.AF_UNIX);s.settimeout(4);s.connect('/run/profiler-io/'+metric+'.sock')
 try:s.sendall(b'{}\n');assert s.recv(16)==b''
 except (ConnectionResetError,BrokenPipeError):pass
 s.close()
"""
    subprocess.run(
        docker
        + [
            "run",
            "--rm",
            "--pull",
            "never",
            "--network",
            "none",
            "--user",
            "10000:10000",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--read-only",
            "--mount",
            f"type=bind,src={specs[0]['endpoint']},dst=/run/profiler-io,readonly",
            "--entrypoint",
            "python3",
            image,
            "-B",
            "-c",
            foreign,
        ],
        check=True,
    )
    print("Stale lifetime and same-UID foreign container rejected", flush=True)
    time.sleep(4)
    for i in range(3):
        for w in "AB":
            (tmp / ("scratch-" + w) / ("two-" + str(i))).touch()
        time.sleep(5)
    wait_file(tmp / "scratch-B/ready-resumed")
    time.sleep(4)
    (tmp / "scratch-B/resumed-0").touch()
    assert ps["B"].wait(timeout=85) == 0
    mgr.stdin.close()
    assert mgr.wait(timeout=35) == 0
    mgr = None
    (tmp / "scratch-A/helper-down").touch()
    assert ps["A"].wait(timeout=55) == 0
finally:
    for w in ps:
        subprocess.run(
            docker + ["rm", "-f", project + "-" + w.lower()],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    if mgr:
        if not mgr.stdin.closed:
            mgr.stdin.close()
        assert mgr.wait(timeout=40) == 0
    subprocess.run(
        ["sudo", "-n", "chown", "-hR", f"{os.getuid()}:{os.getgid()}", tmp], check=True
    )
subprocess.run(
    [sys.executable, "-B", v / "verify.py", tmp, bundle / "worker/agent-profiler"],
    check=True,
)
print("store:", tmp / "data")
