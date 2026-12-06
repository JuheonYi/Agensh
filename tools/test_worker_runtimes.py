import json
from pathlib import Path
import subprocess
import os
import sys
import tomllib

import pytest
import yaml

from tools import team_config, worker_runtimes
from agent.runtimes.codex.configure import configure

ROOT = Path(__file__).resolve().parents[1]
MIXED = ROOT / "config/teams/mixed-runtimes/config.json"


def test_legacy_and_extended_snapshots(tmp_path):
    p = tmp_path / "s.json"
    legacy = team_config.load(ROOT / "config/teams/sol1-luna15/config.json")
    assert legacy["version"] == 1 and "runtime" not in legacy["workers"][0]
    team_config.write_snapshot(legacy, p)
    assert worker_runtimes.selection(team_config.read_snapshot(p)["workers"][0]) == ("copilot", "legacy")
    mixed = team_config.load(MIXED)
    assert mixed["version"] == 2
    assert [worker_runtimes.selection(w) for w in mixed["workers"]] == [
        ("copilot", "legacy"),
        ("codex", "ghc"),
        ("codex", "openai"),
    ]
    assert "runtime_versions" not in mixed and "copilot_cli_version" not in legacy
    p.write_text(json.dumps(mixed))
    assert team_config.read_snapshot(p) == mixed
    mixed["workers"][1]["route"] = "openai"
    p.write_text(json.dumps(mixed))
    with pytest.raises(ValueError, match="hash mismatch"):
        team_config.read_snapshot(p)


@pytest.mark.parametrize(
    "bad",
    [
        {"runtime": "codxe"},
        {"runtime": "codex"},
        {"runtime": "codex", "route": "default"},
        {
            "runtime": "codex",
            "route": "ghc",
            "endpoint": "https://mcg-aiservice-westus3.openai.azure.com/openai/v1",
        },
        {"route": "openai"},
        {"runtime": "codex", "route": None},
    ],
)
def test_invalid_combinations(tmp_path, bad):
    p = tmp_path / "team.json"
    p.write_text(json.dumps({"agents": [{"model": "gpt-5.4", **bad}]}))
    with pytest.raises(ValueError):
        team_config.load(p)


def test_route_sensitive_compose(tmp_path):
    team = team_config.load(MIXED)
    p = tmp_path / "s.json"
    team_config.write_snapshot(team, p)
    doc = yaml.safe_load(
        subprocess.check_output(
            [sys.executable, "-B", str(ROOT / "tools/gen-compose-prod.py")],
            env=dict(os.environ, AGENT_TEAM_SNAPSHOT=str(p), PBENCH_WORKERS_PER_TEAM="3"),
        )
    )
    s = doc["services"]
    gh = s["agent-worker2"]
    api = s["agent-worker3"]
    assert gh["image"] == api["image"] and gh["image"] != s["agent-worker1"]["image"]
    for i, worker, route, service in [(2, gh, "ghc", "egress-proxy"), (3, api, "openai", "openai-egress")]:
        assert worker["environment"]["WORKER_BASE_URL"] == f"http://{service}:4180/v1"
        assert worker["environment"]["WORKER_ROUTE"] == route
        assert not any(k.startswith("COPILOT_") for k in worker["environment"])
        assert s[f"mini-router-worker{i}"]["environment"]["AGENT_KIND"] == "codex"
        assert service in worker["depends_on"]
    assert "direct-workers" not in gh.get("networks", [])
    assert set(s["openai-egress"]["networks"]) == {"direct-workers", "egress"}
    assert set(api["networks"]) == {"direct-workers", "default"}
    assert all("/run/secrets/openai-key" not in str(v) for n, v in s.items() if n != "openai-egress")
    assert doc["networks"]["direct-workers"]["internal"] is True


def test_policy_renderer_preserves_shims_timeout_and_route(tmp_path):
    env = dict(
        GITEA_HOST="http://gitea:3000",
        GITEA_TOKEN='test$"a',
        AGENT_NAME="worker",
        MATTERMOST_HOST="http://mm",
        MATTERMOST_TOKEN="test",
        BOARD_SERVICE_URL="http://board",
        BOARD_IDS="pbench-top",
        AGENT_NODE="/node",
        WORKER_MODEL="gpt-5.4",
        WORKER_BASE_URL="http://egress-proxy:4180/v1",
        WORKER_EFFORT="high",
        WORKER_ROUTE="ghc",
        MCP_TOOL_TIMEOUT_MS="180000",
    )
    configure(tmp_path, env, ROOT / "agent/config", lambda: {"models": [{"slug": "gpt-5.4"}]})
    d = tomllib.loads((tmp_path / "config.toml").read_text())
    assert Path(d["model_catalog_json"]).is_file()
    assert d["model_providers"]["agensh"]["base_url"] == env["WORKER_BASE_URL"]
    assert d["mcp_servers"]["gitea"]["env"]["GITEA_ACCESS_TOKEN"] == env["GITEA_TOKEN"]
    assert set(d["mcp_servers"]) == {"gitea", "mattermost", "board"}
    assert all(
        s["args"][0].endswith("mcp-notice-shim.cjs") and s["tool_timeout_sec"] == 180
        for s in d["mcp_servers"].values()
    )
    assert "delete_branch" in d["mcp_servers"]["gitea"]["disabled_tools"]
    with pytest.raises(ValueError, match="absent"):
        configure(tmp_path, env, ROOT / "agent/config", lambda: {"models": []})


def test_source_aware_helpers_without_sudo_or_docker(tmp_path):
    from shutil import copy2

    root = tmp_path / "sources"
    old, new = root / "Agensh", root / "Agensh-agent-extension"
    for directory in (old, new, root / "ProgramBench"):
        directory.mkdir(parents=True)
    infra = tmp_path / "disk/.infra"
    bin_dir = infra / "bin"
    bin_dir.mkdir(parents=True)
    (infra / "runtime").mkdir()
    (infra / "runtime/engine.json").write_text('{"pid":1}')
    for name in ("workspace-env", "in-env"):
        copy2(ROOT / "docker/worktree-helpers" / name, bin_dir / name)
    # The fake binaries validate the exact --wdns and forwarded env, without entering any namespace.
    fakes = tmp_path / "fake-bin"
    fakes.mkdir()
    for name, script in {
        "docker": 'printf "%s\\n" "$FAKE_DOCKER_ROOT"',
        "sudo": 'test "$1" = -n && shift; exec "$@"',
        "nsenter": 'while [ "$1" != setpriv ]; do case "$1" in --wdns=*) cd "${1#--wdns=}" || exit;; esac; shift; done; exec "$@"',
        "setpriv": 'while [ "$1" != env ]; do shift; done; exec env -i "$@"',
    }.items():
        target = fakes / name
        target.write_text("#!/bin/sh\nset -eu\n" + script + "\n")
        target.chmod(0o700)
    env = dict(
        PATH=f"{fakes}:" + os.environ["PATH"],
        AGENSH_CODE_ROOT=str(root),
        FAKE_DOCKER_ROOT=str(infra / "docker"),
    )
    for source in (old, new):
        if source == new:
            env["AGENSH_SOURCE_ROOT"] = str(new)
        output = subprocess.check_output(
            [bin_dir / "in-env", "sh", "-c", 'pwd -P; printf "%s\\n" "$PROGRAMBENCH_REPO"'],
            env=env,
            text=True,
        )
        assert output.splitlines() == [str(source), str(root / "ProgramBench")]
    result = subprocess.run(
        [bin_dir / "workspace-env", "true"],
        env=dict(env, AGENSH_SOURCE_ROOT=str(root / "missing")),
        capture_output=True,
    )
    assert result.returncode != 0


def test_direct_egress_refuses_other_models_and_paths(monkeypatch):
    import http.client
    import http.server
    import threading
    from tools.llm import openai_egress

    # No upstream connection may even be constructed for a rejected request.
    monkeypatch.setattr(openai_egress, "HTTPSConnection", lambda *a, **k: pytest.fail("upstream contacted"))
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), openai_egress.Handler) as s:
        s.models = {"gpt-5.4"}
        s.api_key = "fixture"
        t = threading.Thread(target=s.serve_forever, daemon=True)
        t.start()
        try:
            for path, body, status in [
                ("/v1/responses", '{"model":"not-assigned"}', 403),
                ("/v1/responses", "{", 400),
                ("/v1/anything", "{}", 404),
            ]:
                c = http.client.HTTPConnection("127.0.0.1", s.server_port)
                c.request("POST", path, body)
                assert c.getresponse().status == status
                c.close()
        finally:
            s.shutdown()
            t.join()


def test_preflight_separates_same_model_on_distinct_routes(tmp_path, monkeypatch):
    from tools.llm import preflight

    p = tmp_path / "profile"
    p.write_text("")
    calls = []
    monkeypatch.setattr(sys, "argv", ["preflight", str(MIXED), str(p)])
    monkeypatch.setattr(preflight, "probe", lambda w, p, c: calls.append((w["model"], w["route"])))
    assert preflight.main() == 0
    assert calls == [("gpt-5.4", "legacy"), ("gpt-5.4", "ghc"), ("gpt-5.4", "openai")]


@pytest.mark.parametrize('overrides', [{}, {'CODEX_CLI_VERSION':'0.172.1'},
    {'CODEX_CLI_VERSION':'0.172.1','CODEX_ACP_VERSION':'2.12.2'}])
def test_codex_image_build_arguments(tmp_path, overrides):
    fake = tmp_path / 'docker'
    fake.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\"\n")
    fake.chmod(0o700)
    argv = subprocess.check_output([ROOT/'scripts/build_codex_worker.sh','jgm__pandoc.5caad90'],
        env={'PATH':str(tmp_path)+':'+os.environ['PATH'], 'TAG':'test', **overrides},text=True).splitlines()
    args = [argv[i+1] for i,v in enumerate(argv) if v=='--build-arg']
    assert set(args) == {'TASK_IMAGE=programbench/jgm_1776_pandoc.5caad90:task_cleanroom_v6',
                         *(f'{k}={v}' for k,v in overrides.items())}
    assert argv[argv.index('-t') + 1] == 'omcgitea-agent-pandoc-0bd6eff649e67188:test-codex'


def test_live_versions_verified_against_image_id(monkeypatch):
    from tools import prepare_launch

    image_id = "sha256:" + "7a" * 32
    expected = {"cli": "0.172.0", "acp": "2.12.1"}
    actual = expected.copy()

    def run(argv, **kwargs):
        assert argv[:2] == ["/selected/in-env", "docker"]
        if argv[2:4] == ["image", "inspect"] and argv[-1] == "image:tag":
            return image_id
        assert image_id in argv and "image:tag" not in argv
        if argv[2:4] == ["image", "inspect"]:
            return json.dumps({"io.agensh.codex." + k + "-version": v for k, v in expected.items()})
        assert "--network" in argv and "--pull" in argv
        return json.dumps(actual)

    monkeypatch.setattr(prepare_launch.subprocess, "check_output", run)
    pin = lambda: prepare_launch.pin_worker_image("image:tag", {}, Path("/selected"), "codex")
    assert pin() == dict(expected, image_id=image_id, image="image:tag")
    actual["cli"] = "0.172.1"
    with pytest.raises(ValueError, match="build ARG labels"):
        pin()


def test_tag_derivation_precedes_pinning_and_failure_leaves_env_unchanged(tmp_path):
    from tools.prepare_launch import pin_profile_images

    team = team_config.load(MIXED)
    f = tmp_path / "profile.env"
    src = "AGENT_IMAGE=org/task:ref\nAGENT_IMAGE_CODEX=org/task:ref-codex\n"
    f.write_text(src)
    params = dict(line.split("=", 1) for line in src.splitlines())
    ids = {k: "sha256:" + str(i) * 64 for i, k in enumerate(("copilot", "codex"), 1)}
    seen = []

    def pin(tag, kind):
        seen.append((tag, kind))
        if kind == "codex" and len(seen) == 2:
            raise ValueError("missing image")
        return {"image": tag, "image_id": ids[kind]}

    with pytest.raises(ValueError, match="missing image"):
        pin_profile_images(f, params, team, pin)
    assert f.read_text() == src and params["AGENT_IMAGE"] == "org/task:ref"
    receipt = pin_profile_images(f, params, team, pin)
    assert seen == [("org/task:ref", "copilot"), ("org/task:ref-codex", "codex")] * 2
    assert params == {"AGENT_IMAGE": ids["copilot"], "AGENT_IMAGE_CODEX": ids["codex"]}
    assert {k: v["image_id"] for k, v in receipt.items()} == ids


@pytest.mark.parametrize(
    "version,workers,gateways,azure,base",
    [
        (1, [{"endpoint": "https://azure"}], {"egress-proxy"}, True, True),  # legacy contract
        (2, [{"runtime": "copilot", "route": "legacy", "endpoint": "https://azure"}], set(), True, False),
        (2, [{"runtime": "codex", "route": "ghc", "endpoint": None}], {"egress-proxy"}, False, False),
        (2, [{"runtime": "codex", "route": "openai", "endpoint": None}], {"openai-egress"}, False, False),
        (
            2,
            [
                {"runtime": "copilot", "route": "legacy", "endpoint": None},
                {"runtime": "codex", "route": "ghc", "endpoint": None},
            ],
            {"egress-proxy"},
            False,
            True,
        ),
        (
            2,
            [
                {"runtime": "codex", "route": "ghc", "endpoint": None},
                {"runtime": "codex", "route": "openai", "endpoint": None},
            ],
            {"egress-proxy", "openai-egress"},
            False,
            False,
        ),
    ],
)
def test_frozen_team_route_requirements(version, workers, gateways, azure, base):
    req = worker_runtimes.route_requirements({"version": version, "workers": workers})
    assert (req.gateways, req.azure, req.worker_base) == (gateways, azure, base)
