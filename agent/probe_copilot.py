"""Build-time ACP capability check. No credentials, model requests or user HOME."""
import json
import os
from pathlib import Path
import queue
import signal
import subprocess
import tempfile
import threading
import time


def stop_probe(process, grace=10):
    """Reap the isolated Linux probe, including wrappers holding its stdout open."""
    pid = process.pid  # start_new_session=True: this is also our private process group
    try:
        os.killpg(pid, signal.SIGTERM)
        deadline = time.monotonic() + grace
        # Observe exit without reaping: the group ID cannot be reused before
        # we dispose of any descendants left by the npm launcher.
        while not os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT):
            left = deadline - time.monotonic()
            if left <= 0:
                break
            time.sleep(min(.05, left))
    finally:
        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()


def probe(version, explicit):
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        copilot = home / ".copilot"
        copilot.mkdir()
        env = dict(HOME=tmp, COPILOT_HOME=str(copilot), PATH="/opt/agentrt/bin:/usr/bin:/bin",
                   COPILOT_OFFLINE="true", COPILOT_AUTO_UPDATE="false",
                   COPILOT_ENABLE_ALT_PROVIDERS="true", COPILOT_PROVIDER_TYPE="openai",
                   COPILOT_PROVIDER_WIRE_API="responses", COPILOT_PROVIDER_BASE_URL="http://127.0.0.1:1/v1",
                   COPILOT_PROVIDER_API_KEY="probe", OPENAI_API_KEY="probe",
                   COPILOT_MODEL="gpt-5.6-sol", COPILOT_PROVIDER_MODEL_ID="gpt-5.6-sol",
                   COPILOT_PROVIDER_WIRE_MODEL="gpt-5.6-sol", COPILOT_PROVIDER_MAX_PROMPT_TOKENS="272000")
        command = ["/opt/agentrt/bin/node", "/opt/copilot-cli/node_modules/.bin/copilot",
                   "--acp", "--stdio", "--no-auto-login", "--no-auto-update"]
        if explicit:
            command.append("--no-remote")
        with (home / "stderr").open("w+") as errors, subprocess.Popen(
            command, env=env, cwd=home, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=errors, text=True, start_new_session=True,
        ) as process:
            replies = queue.Queue()
            def read():
                for line in process.stdout:
                    replies.put(line)
                replies.put(None)
            threading.Thread(target=read, daemon=True).start()

            def send(i, method, params):
                process.stdin.write(json.dumps(dict(jsonrpc="2.0", id=i, method=method, params=params)) + "\n")
                process.stdin.flush()
            def request(i, method, params):
                send(i, method, params)
                end = time.monotonic() + 30
                while True:
                    line = replies.get(timeout=max(0, end - time.monotonic()))
                    if line is None:
                        raise EOFError
                    message = json.loads(line)
                    if message.get("id") == i and "method" not in message:
                        if "error" in message:
                            raise ValueError(f"{method} failed: {message['error']}")
                        return message["result"]
            try:
                info = request(1, "initialize", {"protocolVersion": 1, "clientCapabilities": {}})
                if info["agentInfo"]["version"] != version:
                    raise ValueError(f"ACP runtime version differs from requested {version}: {info['agentInfo']}")
                sid = request(2, "session/new", {"cwd": tmp, "mcpServers": []})["sessionId"]
                events = copilot / "session-state" / sid / "events.jsonl"
                # Some CLIs defer the journal until the first prompt. The model
                # endpoint is an unused loopback port and the build step has no network.
                send(3, "session/prompt", {"sessionId": sid, "prompt": [{"type":"text", "text":"probe"}]})
                end = time.monotonic() + 15
                start = None
                while start is None and time.monotonic() < end:
                    if events.is_file():
                        with events.open() as stream:
                            start = next((e["data"] for line in stream if line.endswith("\n")
                                          and (e := json.loads(line))["type"] == "session.start"), None)
                    if start is None:
                        time.sleep(.05)
                if not start or start.get("copilotVersion") != version or start.get("remoteSteerable", False if explicit else None) is not False:
                    raise ValueError("ACP did not establish the requested version and non-remote session")
                return True
            except (BrokenPipeError, EOFError):
                errors.seek(0)
                detail = errors.read()
                if explicit and "--no-remote was removed" in detail:
                    return False
                raise RuntimeError(f"ACP startup failed: {detail}") from None
            finally:
                stop_probe(process)


if __name__ == "__main__":
    version = os.environ["COPILOT_CLI_VERSION"]
    explicit = probe(version, True)
    if not explicit:
        probe(version, False)
    policy = "explicit-flag" if explicit else "verified-default-off"
    Path("/opt/copilot-cli/acp-remote-policy").write_text(policy + "\n")
    print(f"Verified Copilot {version}: ACP initialize + session/new, remote policy={policy}")
