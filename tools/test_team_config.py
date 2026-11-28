import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parents[1]))
from tools import team_config
from tools.llm import providers


ROOT = Path(__file__).parents[1]


def config(tmp_path, agents):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"agents": agents}))
    return path


def test_order_counts_and_provider_presets(tmp_path):
    path = config(tmp_path, [
        {"count": 2, "model": "gpt-6-astra"},
        {"count": 4, "model": "gpt-5.1", "endpoint": "https://mcg-openai-eastus2.openai.azure.com/"},
        {"count": 2, "model": "gpt-5.4", "endpoint": "https://MCG-AIService-WestUS3.openai.azure.com/openai/v1/"},
    ])
    data = team_config.load(path)
    assert len(data["workers"]) == 8
    assert data["team_slug"] == "n8_gpt6-astrax2_gpt5.1x4_gpt5.4x2"
    assert [w["agent"] for w in data["workers"]] == [f"pbench-worker{i}" for i in range(1, 9)]
    assert data["workers"][0]["endpoint"] is None
    assert data["workers"][2]["provider_type"] == "azure"
    assert data["workers"][6]["provider_type"] == "openai"
    assert data["workers"][2]["api_version"] == "2025-01-01-preview"
    assert data == team_config.load(path)
    assert data["config_hash"] in team_config.run_id(data)


def test_sol_one_luna_fifteen_worker_mapping(tmp_path):
    path = config(tmp_path, [
        {"count": 1, "model": "gpt-5.6-sol"},
        {"count": 15, "model": "gpt-5.6-luna"},
    ])
    team = team_config.load(path)
    assert len(team["workers"]) == 16
    assert team["team_slug"] == "n16_gpt5.6-solx1_gpt5.6-lunax15"
    assert team["workers"][0]["model"] == "gpt-5.6-sol"
    assert all(w["model"] == "gpt-5.6-luna" for w in team["workers"][1:])
    snapshot = tmp_path / "team.json"
    team_config.write_snapshot(team, snapshot)
    env = {**os.environ, "PBENCH_WORKERS_PER_TEAM": "16", "AGENT_TEAM_SNAPSHOT": str(snapshot)}
    document = yaml.safe_load(subprocess.check_output(
        [sys.executable, "-B", str(ROOT / "tools/gen-compose-prod.py")], env=env, text=True))
    services = document["services"]
    assert len([name for name in services if name.startswith("agent-worker")]) == 16
    assert len([name for name in services if name.startswith("mini-router-worker")]) == 16
    assert not any(name.startswith("llm-") for name in services)
    for index, worker in enumerate(team["workers"], 1):
        environment = services[f"agent-worker{index}"]["environment"]
        assert worker["agent"] == f"pbench-worker{index}"
        assert environment["ANTHROPIC_MODEL"] == worker["model"]
        assert environment["ANTHROPIC_BASE_URL"] == "http://egress-proxy:4180/v1"
        assert environment["COPILOT_PROVIDER_WIRE_API"] == "responses"
        assert environment["COPILOT_AGENT_REASONING_EFFORT"] == "high"
        assert environment["COPILOT_PROVIDER_MAX_PROMPT_TOKENS"] == "272000"


@pytest.mark.parametrize("agent", [
    {"count": 0, "model": "gpt-5.1"}, {"count": True, "model": "gpt-5.1"},
    {"count": 1.5, "model": "gpt-5.1"}, {"model": "unknown"},
    {"model": "gpt-5.1", "endpoint": "https://unregistered.example"},
    {"model": "gpt-6-astra", "endpoint": "https://mcg-openai-eastus2.openai.azure.com"},
    {"model": "gpt-5.1", "endpoint": None},
    {"model": "gpt-5.1", "api_key": "do-not-store"},
])
def test_invalid_team_fails_without_fallback(tmp_path, agent):
    with pytest.raises(ValueError):
        team_config.load(config(tmp_path, [agent]))


def test_slug_truncation_hash_and_snapshot_preservation(tmp_path):
    agents = [{"count": 100, "model": model} for model in providers.MODELS]
    data = team_config.load(config(tmp_path, agents))
    assert len(data["team_slug"]) <= 64
    assert data["team_slug"].endswith("...")
    snapshot = tmp_path / "trajectory/team_config.json"
    team_config.write_snapshot(data, snapshot)
    before = (snapshot.read_bytes(), snapshot.stat().st_mtime_ns)
    team_config.write_snapshot(data, snapshot)
    assert before == (snapshot.read_bytes(), snapshot.stat().st_mtime_ns)
    assert team_config.archived(snapshot.parent, [w["agent"] for w in data["workers"]]) == data
    with pytest.raises(ValueError, match="worker directories"):
        team_config.archived(snapshot.parent, ["pbench-worker1"])
    snapshot.write_text(snapshot.read_text().replace("gpt-6-astra", "wrong-model"))
    with pytest.raises(ValueError, match="hash mismatch"):
        team_config.read_snapshot(snapshot)


def test_endpoint_changes_identity_and_explicit_count_conflicts(tmp_path):
    a = team_config.load(config(tmp_path, [{"model": "gpt-5.1"}]))
    b = team_config.load(config(tmp_path, [{"model": "gpt-5.1", "endpoint": next(iter(providers.ENDPOINTS))}]))
    assert a["team_slug"] == b["team_slug"] and a["config_hash"] != b["config_hash"]
    command = [sys.executable, "-B", str(ROOT / "tools/team_config.py"), "count", str(tmp_path / "config.json")]
    result = subprocess.run(command, env={**os.environ, "WORKERS": "8"}, capture_output=True, text=True)
    assert result.returncode != 0 and "conflicts" in result.stderr


def test_generated_compose_shared_services_and_worker_settings(tmp_path):
    team = team_config.load(config(tmp_path, [
        {"model": "gpt-6-astra"}, {"count": 2, "model": "gpt-5.1", "endpoint": next(iter(providers.ENDPOINTS))},
    ]))
    snapshot = tmp_path / "team.json"
    team_config.write_snapshot(team, snapshot)
    env = {**os.environ, "PBENCH_WORKERS_PER_TEAM": "3", "AGENT_TEAM_SNAPSHOT": str(snapshot)}
    text = subprocess.check_output([sys.executable, "-B", str(ROOT / "tools/gen-compose-prod.py")], env=env, text=True)
    document = yaml.safe_load(text)
    services = document["services"]
    gateways = [k for k in services if k.startswith("llm-")]
    assert len(gateways) == 1
    assert len([k for k in services if k.startswith("agent-worker")]) == 3
    assert services["agent-worker1"]["environment"]["ANTHROPIC_MODEL"] == "gpt-6-astra"
    assert services["agent-worker1"]["environment"]["ANTHROPIC_BASE_URL"] == "http://egress-proxy:4180/v1"
    for i in (2, 3):
        worker = services[f"agent-worker{i}"]
        assert worker["environment"]["COPILOT_PROVIDER_TYPE"] == "azure"
        assert worker["environment"]["ANTHROPIC_BASE_URL"] == f"http://{gateways[0]}:4180"
        assert worker["depends_on"][gateways[0]]["condition"] == "service_healthy"
    assert all("/auth" not in str(services[f"agent-worker{i}"]["volumes"]) for i in (1, 2, 3))
    env.pop("AGENT_TEAM_SNAPSHOT")
    legacy = yaml.safe_load(subprocess.check_output(
        [sys.executable, "-B", str(ROOT / "tools/gen-compose-prod.py")], env=env, text=True))
    assert not any(k.startswith("llm-") for k in legacy["services"])
    assert "${ANTHROPIC_MODEL:-gpt-5.6-sol}" in legacy["services"]["agent-worker1"]["environment"].values()


def test_azure_routes_reject_arbitrary_urls():
    worker = providers.resolve("gpt-5.1", next(iter(providers.ENDPOINTS)))
    path = "/openai/deployments/gpt-5.1/chat/completions?api-version=2025-01-01-preview"
    assert providers.azure_url(worker, path) == worker["endpoint"] + path
    for invalid in ("https://other.example/path", "/models", "/openai/deployments/other/chat/completions"):
        with pytest.raises(ValueError):
            providers.azure_url(worker, invalid)


def test_azure_gateway_refreshes_tokens_and_preserves_wire_payload(monkeypatch):
    import http.server
    import io
    import threading
    import time
    import urllib.error
    import urllib.request

    import azure.identity
    from azure.core.credentials import AccessToken
    from tools.llm import azure_proxy

    class Credential:
        def __init__(self):
            self.calls = 0
            self.closed = False

        def get_token(self, *_args, **_kwargs):
            self.calls += 1
            return AccessToken(f"token-{self.calls}", int(time.time()) + (1 if self.calls == 1 else 3600))

        def close(self):
            self.closed = True

    credential = Credential()
    def create_credential(**kwargs):
        assert kwargs["exclude_managed_identity_credential"] is True
        return credential
    monkeypatch.setattr(azure.identity, "DefaultAzureCredential", create_credential)
    real_server, real_open = http.server.ThreadingHTTPServer, urllib.request.urlopen
    ready, servers, forwarded = threading.Event(), [], []

    def create_server(address, handler):
        server = real_server(("127.0.0.1", 0), handler)
        servers.append(server)
        ready.set()
        return server

    def urlopen(request, *args, **kwargs):
        if isinstance(request, urllib.request.Request) and request.full_url.startswith("https://mcg"):
            forwarded.append(request)
            response = io.BytesIO(b'{"ok":true}')
            response.code, response.headers = 200, {"Content-Type": "application/json"}
            return response
        return real_open(request, *args, **kwargs)

    monkeypatch.setattr(http.server, "ThreadingHTTPServer", create_server)
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.delenv("AZURE_CONFIG_DIR", raising=False)
    worker = providers.resolve("gpt-5.4", list(providers.ENDPOINTS)[1])
    thread = threading.Thread(target=azure_proxy.serve, args=(worker,), daemon=True)
    thread.start()
    assert ready.wait(10)
    base = f"http://127.0.0.1:{servers[0].server_port}"
    try:
        payload = b'{"model":"gpt-5.4","input":"probe","stream":true}'
        with real_open(urllib.request.Request(base + "/openai/v1/responses", data=payload)) as response:
            assert response.status == 200 and response.read() == b'{"ok":true}'
        assert len(forwarded) == 1 and forwarded[0].data == payload
        assert forwarded[0].get_header("Authorization") == "Bearer token-2"
        assert credential.calls == 2  # Expiring startup token was refreshed before forwarding.
        with pytest.raises(urllib.error.HTTPError) as error:
            real_open(urllib.request.Request(base + "/openai/v1/responses", data=b'{"model":"wrong"}'))
        assert error.value.code == 502 and len(forwarded) == 1
    finally:
        servers[0].shutdown()
        thread.join(10)
    assert not thread.is_alive() and credential.closed


