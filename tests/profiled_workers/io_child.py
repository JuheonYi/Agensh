"""Native test hook: performs independent byte-counted work below the real Copilot process."""

import json
import sys
import os
import time
import socket
import threading
from pathlib import Path

j = json.load(sys.stdin)
turn = j.get("prompt", "").strip()
name = os.environ["AGENSH_PROFILE_NAME"]
if turn not in ("two", "resumed"):
    sys.exit(0)
scratch = Path("/scratch")
pid = os.getpid()
ticks = int(Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19])
result = {"pid": pid, "ticks": ticks, "ns": os.readlink("/proc/self/ns/pid"), "ops": []}
(scratch / ("ready-" + turn)).write_text(str(pid))


def procbytes():
    return int(
        next(
            k.split()[1]
            for k in Path("/proc/self/io").read_text().splitlines()
            if k.startswith("write_bytes:")
        )
    )


listen = socket.socket()
listen.bind(("127.0.0.1", 0))
listen.listen(1)
send = socket.create_connection(listen.getsockname())
recv, _ = listen.accept()
for i in range(3 if turn == "two" else 1):
    marker = scratch / (turn + "-" + str(i))
    until = time.monotonic() + 70
    while not marker.is_file():
        if time.monotonic() > until:
            sys.exit("barrier timeout")
        time.sleep(0.05)
    op, n = (
        (
            {
                ("A", 0): ("disk", 64 << 20),
                ("B", 1): ("net", 2 << 20),
                ("A", 2): ("net", 1 << 20),
                ("B", 2): ("disk", 16 << 20),
            }.get((name, i), ("none", 0))
        )
        if turn == "two"
        else ("net", 1 << 20)
    )
    before = procbytes()
    start = time.time()
    ack = [0]
    if op == "disk":
        with (scratch / "known-bytes").open("wb", buffering=0) as f:
            f.write(b"d" * n)
            os.fsync(f.fileno())
    if op == "net":

        def receive():
            while ack[0] < n:
                ack[0] += len(recv.recv(min(65536, n - ack[0])))

        th = threading.Thread(target=receive)
        th.start()
        send.sendall(b"x" * n)
        th.join()
        assert ack[0] == n
    result["ops"].append(
        dict(
            index=i,
            op=op,
            start=start,
            end=time.time(),
            bytes=n,
            disk=procbytes() - before,
            received=ack[0],
        )
    )
time.sleep(3)
Path("/tmp/io-" + turn + ".json").write_text(json.dumps(result))
