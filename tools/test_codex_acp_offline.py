"""Opt-in test of the LOCKED, unmodified ACP adapter/native Codex, with no external network."""

import importlib.util
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from agent.runtimes.codex.configure import configure
from agent import archive
from tools.llm import openai_egress

ROOT = Path(__file__).resolve().parents[1]
MODEL = "gpt-5.4"


class Client:
    def __init__(self, binary, env, cwd, tmp):
        self.log = tmp / "acp-stderr"
        self.messages = queue.Queue()
        self.events = []
        with self.log.open("a") as log:
            self.p = subprocess.Popen(
                [binary],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=log,
                env=env,
                cwd=cwd,
                start_new_session=True,
                text=True,
            )

        def read():
            for line in self.p.stdout:
                self.messages.put(json.loads(line))
            self.messages.put(None)

        threading.Thread(target=read, daemon=True).start()

    def send(self, method, params, n=None):
        msg = dict(jsonrpc="2.0", method=method, params=params)
        if n is not None:
            msg["id"] = n
        self.write(msg)

    def write(self, msg):
        self.p.stdin.write(json.dumps(msg) + "\n")
        self.p.stdin.flush()

    def reply(self, n, timeout=30):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                m = self.messages.get(timeout=max(0.01, deadline - time.monotonic()))
            except queue.Empty:
                break
            if m is None:
                break
            if m.get("method") == "session/request_permission":
                option = next(x for x in m["params"]["options"] if x["kind"] == "allow_once")
                self.write(
                    {
                        "jsonrpc": "2.0",
                        "id": m["id"],
                        "result": {"outcome": {"outcome": "selected", "optionId": option["optionId"]}},
                    }
                )
            elif "method" in m:
                self.events.append(m)
            elif m.get("id") == n:
                assert "result" in m, (m, self.log.read_text()[-2500:])
                return m["result"]
        raise AssertionError(("timeout/EOF", n, self.log.read_text()[-2500:]))

    def close(self):
        self.p.stdin.close()
        try:
            self.p.wait(timeout=4)
        except subprocess.TimeoutExpired:
            os.killpg(self.p.pid, signal.SIGTERM)
            self.p.wait(timeout=5)


@pytest.mark.skipif(
    not os.getenv("OFFLINE_CODEX_MODULES"),
    reason="requires installed pinned npm dependencies and isolated loopback",
)
@pytest.mark.parametrize("route", ["ghc", "openai"])
def test_real_acp_turns_resume_cancel(tmp_path, monkeypatch, route):
    # Never run the real binaries on a network with a default route or with caller auth.
    assert not any(
        row.split()[1] == "00000000" for row in Path("/proc/net/route").read_text().splitlines()[1:]
    )
    modules = Path(os.environ["OFFLINE_CODEX_MODULES"]).resolve()
    root = tmp_path / "work"
    root.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    (root / "AGENTS.md").write_text("WORKER_INSTRUCTION_MARKER: collaborate on the board.\n")
    seen, errors = [], []
    barrier, release = threading.Event(), threading.Event()
    tool_name = namespace = None

    class Responses(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            assert route == "ghc" and self.path == "/v1/models" and self.headers["version"] == "catalog"
            entry = dict(
                slug=MODEL,
                display_name=MODEL,
                description="offline",
                default_reasoning_level="high",
                supported_reasoning_levels=[dict(effort="high", description="test")],
                shell_type="shell_command",
                visibility="list",
                supported_in_api=True,
                priority=0,
                base_instructions="offline test",
                supports_reasoning_summaries=False,
                support_verbosity=False,
                supports_parallel_tool_calls=False,
                experimental_supported_tools=[],
                input_modalities=["text"],
                context_window=128000,
                truncation_policy=dict(mode="bytes", limit=10000),
                prefer_websockets=False,
            )
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"models": [entry]}).encode())

        def do_POST(self):
            nonlocal tool_name, namespace
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append(req)
            assert self.path == "/v1/responses"
            assert self.headers["Authorization"] == "Bearer fixture-upstream-" + route
            i = len(seen)
            rawtools = json.dumps(req.get("tools", []))
            # Current Codex can expose MCP tools as a namespace of functions.
            if i == 1:
                candidates = [t for t in req["tools"] if t.get("name", "").endswith("board_write")]
                namespace = None
                for ns in req["tools"]:
                    for t in ns.get("tools", []):
                        if t.get("name") == "board_write":
                            candidates = [t]
                            namespace = ns["name"]
                if not candidates or "delete_branch" in rawtools:
                    errors.append(("unexpected tool contract", rawtools[:3500]))
                tool_name = candidates[0]["name"] if candidates else "mcp__gitea__board_write"
                item = {
                    "id": "fc_fixture",
                    "type": "function_call",
                    "status": "completed",
                    "call_id": "call_board",
                    "name": tool_name,
                    "arguments": "{}",
                }
                if namespace:
                    item["namespace"] = namespace
            elif i == 2:
                # Simulate a model trying a non-advertised tool; it must never reach the MCP server.
                item = {
                    "id": "fc_block",
                    "type": "function_call",
                    "status": "completed",
                    "call_id": "call_blocked",
                    "name": tool_name.replace("board_write", "delete_branch"),
                    "arguments": "{}",
                }
                if namespace:
                    item["namespace"] = namespace
            else:
                item = {
                    "id": f"msg_{i}",
                    "type": "message",
                    "role": "assistant",
                    "status": "completed",
                    "content": [{"type": "output_text", "text": f"local-reply-{i}", "annotations": []}],
                }
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            reply = {
                "id": f"resp_{i}",
                "object": "response",
                "status": "in_progress",
                "output": [],
                "model": MODEL,
            }

            def emit(kind, **data):
                data["type"] = kind
                self.wfile.write(("event: " + kind + "\ndata: " + json.dumps(data) + "\n\n").encode())
                self.wfile.flush()

            try:
                emit("response.created", response=reply)
                if "HOLD_TURN" in json.dumps(req["input"]):
                    barrier.set()
                    release.wait(25)
                    return
                emit("response.output_item.added", output_index=0, item={**item, "status": "in_progress"})
                emit("response.output_item.done", output_index=0, item=item)
                emit(
                    "response.completed",
                    response={
                        **reply,
                        "status": "completed",
                        "output": [item],
                        "usage": {"input_tokens": 8, "output_tokens": 2, "total_tokens": 10},
                    },
                )
            except (BrokenPipeError, ConnectionResetError):
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Responses)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    if route == "openai":

        def local_upstream(host, timeout):
            assert host == "api.openai.com"
            return HTTPConnection("127.0.0.1", server.server_port, timeout=timeout)

        monkeypatch.setattr(openai_egress, "HTTPSConnection", local_upstream)
        gateway = ThreadingHTTPServer(("127.0.0.1", 0), openai_egress.Handler)
        gateway.api_key = "fixture-upstream-openai"
        gateway.models = {MODEL}
    else:
        monkeypatch.setenv("UPSTREAM", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("UPSTREAM_AUTH_TOKEN", "fixture-upstream-ghc")
        spec = importlib.util.spec_from_file_location(
            "fixture_ghc_proxy", ROOT / "scripts/strip_metadata_proxy.py"
        )
        proxy = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(proxy)
        gateway = ThreadingHTTPServer(("127.0.0.1", 0), proxy.Handler)
    threading.Thread(target=gateway.serve_forever, daemon=True).start()
    binary = modules / ".bin/codex-acp"
    env = {
        "PATH": str(Path(shutil.which("node")).parent) + ":/usr/bin:/bin",
        "HOME": str(home),
        "CODEX_HOME": str(home / ".codex"),
        "TMPDIR": str(tmp_path),
        "NO_BROWSER": "1",
        "MODEL_PROVIDER": "agensh",
        "INITIAL_AGENT_MODE": "workspace-write",
        "AGENSH_GATEWAY_KEY": "offline-local-key",
        "CODEX_PATH": str(modules / ".bin/codex"),
        "WORKER_BASE_URL": f"http://127.0.0.1:{gateway.server_port}/v1",
        "WORKER_MODEL": MODEL,
        "WORKER_ROUTE": route,
        "WORKER_EFFORT": "high",
    }
    fixture = ROOT / "tools/fixtures/mock_mcp.py"
    ledger = tmp_path / "ledger"
    (tmp_path / "mcp.json.tmpl").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "gitea": {
                        "command": sys.executable,
                        "args": ["-B", str(fixture), str(ledger)],
                        "timeout": "30000",
                        "env": {},
                    }
                }
            }
        )
    )
    (tmp_path / "copilot-deny-tools.json").write_text('["gitea(delete_branch)"]')
    configure(home / ".codex", env, tmp_path)

    def start():
        c = Client(binary, env, root, tmp_path)
        try:
            c.send(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}},
                },
                1,
            )
            assert c.reply(1)["protocolVersion"] == 1
            return c
        except BaseException:
            c.close()
            raise

    def prompt(c, n, text):
        c.send("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": text}]}, n)

    client = None
    try:
        client = start()
        client.send("session/new", {"cwd": str(root), "mcpServers": []}, 2)
        sid = client.reply(2)["sessionId"]
        client.send("session/set_title", {"sessionId": sid, "title": "pbench-worker2"}, 20)
        client.reply(20)
        prompt(client, 3, "FIRST_TURN: use the board tool")
        assert client.reply(3)["stopReason"] == "end_turn"
        assert not errors, errors
        assert ledger.read_text().splitlines() == ["board_write"]
        assert any("fixture-tool-ok" in json.dumps(x) for x in seen)
        assert any("WORKER_INSTRUCTION_MARKER" in json.dumps(x) for x in seen)
        assert any(m["method"] == "session/update" for m in client.events)
        client.close()
        client = start()
        client.send("session/load", {"sessionId": sid, "cwd": str(root), "mcpServers": []}, 4)
        client.reply(4)
        prompt(client, 5, "SECOND_TURN: report the result")
        assert client.reply(5)["stopReason"] == "end_turn"
        assert "FIRST_TURN" in json.dumps(seen[-1]["input"])
        prompt(client, 6, "HOLD_TURN")
        assert barrier.wait(15)
        client.send("session/cancel", {"sessionId": sid})
        assert client.reply(6, timeout=10)["stopReason"] == "cancelled"
        assert all(r["model"] == MODEL for r in seen), [
            (r["model"], str(r.get("instructions", ""))[:180], str(r.get("input", ""))[:120])
            for r in seen
            if r["model"] != MODEL
        ]
    finally:
        release.set()
        if client:
            client.close()
        gateway.shutdown()
        gateway.server_close()
        server.shutdown()
        server.server_close()
    assert list((home / ".codex/sessions").rglob("*.jsonl")), "no activity for watchdog"
    state = tmp_path / "saved/agents/pbench-worker1"
    state.mkdir(parents=True)
    boot = archive.begin(state)
    archive.save(boot, home, root)
    assert archive.check(tmp_path / "saved") == []
