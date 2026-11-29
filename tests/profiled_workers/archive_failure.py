"""Inject profiler failures while the normal bridge preserves a synthetic native archive."""

import json
import os
import socket
import subprocess
import time
import tarfile
from pathlib import Path

mode = os.environ["MODE"]
home = Path("/opt/data/home")
home.mkdir(parents=True, exist_ok=True)
os.chown(home, 10000, 10000)
work = Path("/work")
os.chown(work, 10000, 10000)
(work / "evidence.txt").write_text("must be archived even if observation fails")
cmd = Path("/tmp/native.py")
cmd.write_text(
    'import sys,json\nfor line in sys.stdin:\n q=json.loads(line);print(json.dumps({"jsonrpc":"2.0","id":q["id"],"result":{"stopReason":"end_turn"}}),flush=True)\n'
)
cmd.chmod(0o444)
env = dict(
    os.environ,
    AGENT_HOME="/opt/data",
    ACP_CHILD_UID="10000",
    ACP_CHILD_GID="10000",
    HOME=str(home),
    AGENSH_PROFILE_NAME="failure-" + mode,
)
bridge = subprocess.Popen(
    [
        "python3",
        "-B",
        "/opt/omcgitea/acp-bridge.py",
        "/tmp/acp.sock",
        "10000",
        "10000",
        "--",
        "python3",
        "-B",
        str(cmd),
    ],
    env=env,
    cwd=work,
)
sock = socket.socket(socket.AF_UNIX)
for _ in range(120):
    if Path("/tmp/acp.sock").exists():
        break
    time.sleep(0.05)
sock.connect("/tmp/acp.sock")
rw = sock.makefile("rwb", buffering=0)


def turn(i):
    rw.write(
        (
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": i,
                    "method": "session/prompt",
                    "params": {"sessionId": "fixture", "prompt": []},
                }
            )
            + "\n"
        ).encode()
    )
    assert json.loads(rw.readline())["result"]["stopReason"] == "end_turn"


turn(1)
time.sleep(7 if mode == "missing" else 0.5)
turn(2)
receipt = next(Path("/opt/data/shutdown").glob("*/profiler.json"))
ifirst = json.loads(receipt.read_text())
assert mode == "timeout" or ifirst["status"] == "incomplete", ifirst
bridge.terminate()
sock.shutdown(socket.SHUT_RDWR)
sock.close()
assert bridge.wait(timeout=85) == 0
result = json.loads(receipt.read_text())
assert result["status"] == "incomplete"
assert (
    json.loads(receipt.with_name("manifest.json").read_text())["status"] == "complete"
)
with tarfile.open(receipt.with_name("state.tar.gz")) as tf:
    assert (
        tf.extractfile("work/evidence.txt").read()
        == b"must be archived even if observation fails"
    )
print("VERIFIED", mode, result)
