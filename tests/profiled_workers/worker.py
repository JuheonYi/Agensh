"""Container-side fixture: production bridge, real Copilot ACP, loopback-only model."""

import json
import os
import subprocess
import threading
import uuid
import time
import queue
import socket
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

os.umask(0o077)
work = Path("/work")
home = Path("/opt/data/home")
cop = home / ".copilot"
cop.mkdir(parents=True, exist_ok=True)
(cop / "config.json").write_text(json.dumps({"trustedFolders": ["/work"]}))
for f in [home, cop, cop / "config.json", work]:
    os.chown(f, 10000, 10000)
env = dict(os.environ)
env.update(
    HOME=str(home),
    COPILOT_HOME=str(cop),
    AGENT_HOME="/opt/data",
    ACP_CHILD_UID="10000",
    ACP_CHILD_GID="10000",
)
name = env["AGENSH_PROFILE_NAME"]
api_stage = []


class API(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, body, ct="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", ct)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.reply(
            {
                "object": "list",
                "data": [{"object": "model", "id": "gpt-5.6-sol", "owned_by": "probe"}],
            }
        )

    def do_POST(self):
        time.sleep(2)
        b = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        j = json.loads(b)
        rid = "resp_" + uuid.uuid4().hex
        mid = "msg_" + uuid.uuid4().hex
        text = "ACP_LOCAL_PROBE_OK"
        m = j.get("model", "gpt-5.6-sol")
        it = {
            "type": "message",
            "id": mid,
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        }
        resp = dict(
            id=rid,
            object="response",
            created_at=int(time.time()),
            model=m,
            status="completed",
            output=[it],
            error=None,
            incomplete_details=None,
            usage={
                "input_tokens": 5,
                "output_tokens": 3,
                "total_tokens": 8,
                "input_tokens_details": {"cached_tokens": 0},
                "output_tokens_details": {"reasoning_tokens": 0},
            },
        )
        pending = dict(resp, status="in_progress", output=[], usage=None)
        es = [
            ("response.created", {"response": pending}),
            ("response.in_progress", {"response": pending}),
            (
                "response.output_item.added",
                {"output_index": 0, "item": dict(it, status="in_progress", content=[])},
            ),
            (
                "response.content_part.added",
                {
                    "output_index": 0,
                    "item_id": mid,
                    "content_index": 0,
                    "part": {"type": "output_text", "text": "", "annotations": []},
                },
            ),
            (
                "response.output_text.delta",
                {"output_index": 0, "item_id": mid, "content_index": 0, "delta": text},
            ),
            (
                "response.output_text.done",
                {"output_index": 0, "item_id": mid, "content_index": 0, "text": text},
            ),
            (
                "response.content_part.done",
                {
                    "output_index": 0,
                    "item_id": mid,
                    "content_index": 0,
                    "part": it["content"][0],
                },
            ),
            ("response.output_item.done", {"output_index": 0, "item": it}),
            ("response.completed", {"response": resp}),
        ]
        if j.get("stream"):
            self.reply(
                (
                    "".join(
                        "event: "
                        + k
                        + "\ndata: "
                        + json.dumps(dict(type=k, sequence_number=n, **o))
                        + "\n\n"
                        for n, (k, o) in enumerate(es)
                    )
                    + "data: [DONE]\n\n"
                ).encode(),
                "text/event-stream",
            )
        else:
            self.reply(resp)


srv = ThreadingHTTPServer(("127.0.0.1", 0), API)
threading.Thread(target=srv.serve_forever, daemon=True).start()
env.update(
    COPILOT_OFFLINE="true",
    COPILOT_AUTO_UPDATE="false",
    COPILOT_ENABLE_ALT_PROVIDERS="true",
    COPILOT_PROVIDER_TYPE="openai",
    COPILOT_PROVIDER_WIRE_API="responses",
    COPILOT_PROVIDER_BASE_URL=f"http://127.0.0.1:{srv.server_port}/v1",
    COPILOT_PROVIDER_API_KEY="local-fixture",
    OPENAI_API_KEY="local-fixture",
    COPILOT_MODEL="gpt-5.6-sol",
    COPILOT_PROVIDER_MODEL_ID="gpt-5.6-sol",
    COPILOT_PROVIDER_WIRE_MODEL="gpt-5.6-sol",
    COPILOT_AGENT_REASONING_EFFORT="high",
    COPILOT_PROVIDER_MAX_PROMPT_TOKENS="272000",
)
bridge = subprocess.Popen(
    [
        "python3",
        "-B",
        "/opt/omcgitea/acp-bridge.py",
        "/tmp/agent.sock",
        "10000",
        "10000",
        "--",
        "/usr/local/bin/copilot-wrapped",
        "--plugin-dir",
        "/fixture/plugin",
        "--acp",
        "--stdio",
        "--no-auto-login",
        "--no-auto-update",
        "--no-remote",
        "--disable-builtin-mcps",
        "--no-ask-user",
    ],
    env=env,
    cwd=work,
)
q = queue.Queue()
notif = []
signal_text = []
n = 0
for _ in range(120):
    if Path("/tmp/agent.sock").exists():
        break
    if bridge.poll() is not None:
        raise Exception("bridge failed")
    time.sleep(0.1)


def connect():
    global sock, wr, q
    sock = socket.socket(socket.AF_UNIX)
    sock.connect("/tmp/agent.sock")
    wr = sock.makefile("w")
    q = queue.Queue()
    rd = sock.makefile("r")
    localq = q

    def read():
        for line in rd:
            localq.put(json.loads(line))
        localq.put(None)
        rd.close()

    threading.Thread(target=read, daemon=True).start()


def disconnect():
    wr.close()
    sock.shutdown(socket.SHUT_RDWR)
    sock.close()


def send(x):
    wr.write(json.dumps(x) + "\n")
    wr.flush()


def call(method, params, seconds=25):
    global n
    n += 1
    num = n
    send(dict(jsonrpc="2.0", id=num, method=method, params=params))
    deadline = time.monotonic() + seconds
    while True:
        m = q.get(timeout=max(0.05, deadline - time.monotonic()))
        if m is None:
            raise RuntimeError("ACP EOF: " + str(bridge.poll()))
        if "method" in m:
            if "id" in m:
                send(
                    {
                        "jsonrpc": "2.0",
                        "id": m["id"],
                        "result": {"outcome": {"outcome": "cancelled"}},
                    }
                )
            elif m.get("method") == "session/update":
                u = m.get("params", {}).get("update", {})
                notif.append(u.get("sessionUpdate"))
                text = u.get("content", {})
                signal_text.append(
                    text.get("text", "") if isinstance(text, dict) else ""
                )
        elif m.get("id") == num:
            if "error" in m:
                raise ValueError(str(m["error"])[:400])
            return m.get("result", {})
        if time.monotonic() > deadline:
            raise TimeoutError(method)


def init():
    connect()
    r = call(
        "initialize",
        {
            "protocolVersion": 1,
            "clientCapabilities": {
                "fs": {"readTextFile": False, "writeTextFile": False}
            },
        },
    )
    assert r["agentInfo"]["version"] == env["COPILOT_CLI_VERSION"]


def prompt(sid, text):
    r = call(
        "session/prompt",
        {"sessionId": sid, "prompt": [{"type": "text", "text": text}]},
        95,
    )
    assert r["stopReason"] == "end_turn", r


try:
    init()
    sid = call("session/new", {"cwd": str(work), "mcpServers": []})["sessionId"]
    prompt(sid, "one")
    t1 = time.time()
    time.sleep(7 if name == "A" else 4)
    t2 = time.time()
    prompt(sid, "two")
    print("TURNS", json.dumps([name, sid, t1, t2]), flush=True)
    if name == "B":
        disconnect()
        time.sleep(4)
        init()
        r = call(
            "session/load", {"sessionId": sid, "cwd": str(work), "mcpServers": []}, 50
        )
        prompt(sid, "resume warmup")
        time.sleep(2)
        prompt(sid, "resumed")
        print("RECONNECTED", sid, flush=True)
    if name == "A":
        until = time.monotonic() + 80
        while not Path("/scratch/helper-down").is_file():
            if time.monotonic() > until:
                raise RuntimeError("missing failure-injection barrier")
            time.sleep(0.15)
        time.sleep(2)
        begin = time.time()
        prompt(sid, "nohelper")
        time.sleep(5)
        print("UNAVAILABLE_WINDOW", begin, time.time(), flush=True)
finally:
    bridge.terminate()
    try:
        sock.shutdown(socket.SHUT_RDWR)
        sock.close()
    except OSError:
        pass
    rc = bridge.wait(timeout=95)
    inst = Path("/opt/profiler-home/.agent-profiler")
    ef = inst / "state/errors.log"
    print("FINISH", name, rc, ef.read_text()[-1400:] if ef.exists() else "")
    print(
        "OWNERS",
        [
            (
                j.get("session", {}).get("native_id"),
                j.get("segment"),
                j.get("finalized"),
                j.get("display_name"),
            )
            for f in inst.glob("state/runtime/*/launch.json")
            for j in [json.loads(f.read_text())]
        ],
        flush=True,
    )
    assert rc == 0
    receipt = next(Path("/opt/data/shutdown").glob("*/profiler.json"))
    print("SEALED", json.dumps(json.loads(receipt.read_text())), flush=True)
    with (cop / "session-state" / sid / "events.jsonl").open() as stream:
        events = [json.loads(line) for line in stream]
    start = next(e["data"] for e in events if e["type"] == "session.start")
    assert start["copilotVersion"] == env["COPILOT_CLI_VERSION"]
    policy_path = Path("/opt/copilot-cli/acp-remote-policy")
    if policy_path.is_file() and policy_path.read_text().strip() == "verified-default-off":
        assert start.get("remoteSteerable") is False
    usage = []
    for event in events:
        if event["type"] == "session.remote_steerable_changed":
            assert event["data"].get("remoteSteerable") is False
        if event["type"] == "session.usage_record":
            data = event["data"]
            u = data["usage"]
            key = u.get("apiCallId") or (data.get("apiCallIdFromUsageId") is True
                                         and u["accounting"]["usageId"])
            assert key
            usage.append([key, u["duration"]])
    print("RUNTIME", json.dumps({"version": start["copilotVersion"], "usage": usage}), flush=True)

for proof in Path("/tmp").glob("io-*.json"):
    print("IO", name, proof.stem, proof.read_text(), flush=True)
