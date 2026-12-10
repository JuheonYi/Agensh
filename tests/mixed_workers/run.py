"""Opt-in 1+1 pinned-image test. No real model credentials, no pulls or builds."""

from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor
import json
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from uuid import uuid4

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import prepare_launch
from pbench_task import profile_names, task_key
import team_config
import topologies
import worker_profiling


def main(storage, copilot_ref, codex_ref, bundle=None):
    task = "jgm__pandoc.5caad90"
    model = "gpt-6.1-sol"
    helpers = ROOT / "docker/worktree-helpers"
    stamp = uuid4().hex[:16]
    suffix = "pincheck-" + stamp
    names = profile_names(task, suffix)
    project = names.project
    check_root = storage / ".infra/tmp" if bundle else ROOT / ".runtime-check"
    check_root.mkdir(exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=suffix + ".", dir=check_root))
    lifetime = ExitStack()
    states = [f"{project}_state{i}" for i in (1, 2)]
    env = dict(
        PATH=os.environ["PATH"],
        HOME=str(tmp),
        PYTHONDONTWRITEBYTECODE="1",
        DOCKER_HOST="unix://" + str(storage / ".infra/runtime/docker.sock"),
        DOCKER_CONFIG=str(storage / ".infra/runtime/docker-client"),
        AGENSH_STORAGE_ROOT=str(storage),
        AGENSH_SOURCE_ROOT=str(ROOT),
        AGENSH_CODE_ROOT=str(ROOT.parent),
    )

    def cmd(*args, **kw):
        return subprocess.check_output(
            args, cwd=ROOT, env=env, text=True, timeout=kw.pop("timeout", 120), **kw
        ).strip()

    def docker(*args, **kw):
        return cmd("docker", *args, **kw)

    assert docker("info", "--format", "{{.DockerRootDir}}") == str(storage / ".infra/docker")
    tmp_tag = f"omcgitea-agent-{task_key(task)}:{suffix}"
    aliases = [tmp_tag, tmp_tag + "-codex"]
    # Explicit test inputs. A missing deployment tag is never substituted by the real launcher.
    ids = [docker("image", "inspect", "--format", "{{.Id}}", ref) for ref in (copilot_ref, codex_ref)]
    assert ids[0] != ids[1]
    config = tmp / "smoke.json"
    compose = ["compose", "-p", project, "-f", str(config)]
    created = []
    try:
        for ref, image_id in zip(aliases, ids):
            docker("tag", image_id, ref)
            created.append(ref)
        team = tmp / "team.json"
        team.write_text(
            json.dumps({"agents": [{"model": model}, {"model": model, "runtime": "codex", "route": "ghc"}]})
        )
        expected = team_config.load(team)
        gen = tmp / "generated"
        gen.mkdir()
        envdir = tmp / "profiles"
        options = dict(
            AGENSH_TOPOLOGY_PLAN=str(topologies.prepare("centralized", [w["agent"] for w in expected["workers"]], tmp)),
            PROFILE_SUFFIX=suffix,
            ENV_DIR=str(envdir),
            PBENCH_COMPOSE_DIR=str(gen),
            TASKS=task,
            AGENT_CONFIG=str(team),
            AGENT_IMAGE_TAG=suffix,
            LLM_UPSTREAM="http://offline.invalid",
            LLM_UPSTREAM_TOKEN="fixture-only",
            PBENCH_AGENT_BASE_URL="http://egress-proxy:4180/v1",
        )
        if bundle:
            bundle = Path(bundle).resolve(strict=True)
            store = tmp / "profiler"
            store.mkdir()
            spec, scopes = worker_profiling.prepare_worker_paths(tmp, task, project, expected["workers"], store, bundle, ROOT)
            for i in range(len(scopes)):
                state = tmp / "data-root/agents" / expected["workers"][i]["agent"]
                state.mkdir(parents=True)
                states[i] = str(state)
            options["AGENSH_PROFILE_SPEC"] = json.dumps(spec)
        env.update(options)
        shutil.copyfile(ROOT / "docker/docker-compose.pbench.yml", gen / "pbench-overlay.yml")
        (gen / "machine-overlay.yml").write_text("services: {}\n")
        cmd("bash", "scripts/pbench_gen_env.sh")
        missing = tmp_tag + "-missing"
        try:
            prepare_launch.pin_worker_image(missing, env, helpers, "codex")
        except subprocess.CalledProcessError as error:
            assert list(error.cmd)[1:4] == ["docker", "image", "inspect"] and error.cmd[-1] == missing
        else:
            raise AssertionError("missing runtime image did not fail before the probe")
        assert not docker("image", "ls", "-q", "--filter", "reference=" + missing)
        _, _, _, records = prepare_launch.render(task, names, expected, options, env, live_helpers=helpers)
        assert [records[k]["image_id"] for k in ("copilot", "codex")] == ids
        # Both published test tags now resolve to the WRONG images. Never touch the real tags.
        for a, b in zip(aliases, reversed(ids)):
            docker("tag", b, a)
        assert [docker("image", "inspect", "-f", "{{.Id}}", a) for a in aliases] == ids[::-1]
        actual = json.loads(
            docker(
                "compose",
                "-f",
                str(next(gen.glob("_gen-prod.*.yml"))),
                "-f",
                str(gen / "pbench-overlay.yml"),
                "-f",
                str(gen / "machine-overlay.yml"),
                "--project-directory",
                str(ROOT / "docker"),
                "--env-file",
                str(next(envdir.glob(".env.*"))),
                "config",
                "--format",
                "json",
            )
        )["services"]
        assert actual["act-runner"]["environment"]["GITEA_RUNNER_LABELS"].endswith("://" + ids[0])
        token = tmp / "token"
        token.write_text("fixture-only")
        token.chmod(0o444)
        template = tmp / "mcp.json"
        template.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "gitea": {
                            "type": "stdio",
                            "timeout": "30000",
                            "command": "/usr/bin/python3",
                            "args": ["-B", "/fixture-mcp.py", "/work/tool.ledger"],
                            "env": {},
                        }
                    }
                }
            )
        )
        template.chmod(0o444)
        services = {
            "egress-proxy": {
                "image": "python:3.13-slim",
                "command": ["python3", "-B", "/model.py"],
                "volumes": [f"{HERE}/model.py:/model.py:ro"],
                "healthcheck": {
                    "test": [
                        "CMD",
                        "python3",
                        "-c",
                        "import urllib.request;urllib.request.urlopen('http://127.0.0.1:4180/healthz')",
                    ],
                    "interval": "1s",
                    "timeout": "2s",
                    "retries": 15,
                },
            }
        }
        volumes = {}
        for i in [1, 2]:
            name = "agent-worker" + str(i)
            service = actual[name]
            socket = "sock" + str(i)
            state = states[i-1] if bundle else "state" + str(i)
            volumes[socket] = {}
            if not bundle:
                volumes[state] = {}
            # Keep the rendered image references and worker settings, but replace private
            # tokens, external collaborators and bind mounts with disposable test fixtures.
            services[name] = {
                "image": service["image"],
                "init": True,
                "stop_grace_period": "45s",
                "environment": dict(
                    service["environment"],
                    GITEA_TOKEN_FILE="/fixture-token",
                    MATTERMOST_TOKEN_FILE="/fixture-token",
                ),
                "volumes": [
                    f"{socket}:/var/run/acp",
                    f"{state}:/opt/data",
                    f"{token}:/fixture-token:ro",
                    f"{template}:/opt/omcgitea/config/mcp.json.tmpl:ro",
                    f"{ROOT}/tools/fixtures/mock_mcp.py:/fixture-mcp.py:ro",
                    f"{ROOT}/agent/acp-bridge.py:/opt/omcgitea/acp-bridge.py:ro",
                    f"{ROOT}/agent/archive.py:/opt/omcgitea/archive.py:ro",
                ],
            }
            services[name]["volumes"].extend(v for v in service["volumes"]
                                             if v["target"].startswith("/opt/omcgitea/prompts/"))
            if bundle:
                targets = {"/opt/agensh-profiler", "/opt/omcgitea/profiling.py", "/run/profiler-io", "/profiler", "/opt/profiler-home"}
                mounts = [v for v in service["volumes"] if v["target"] in targets]
                assert {m["target"] for m in mounts} == targets
                services[name]["volumes"].extend(mounts)
        if bundle:
            manager = lifetime.enter_context(worker_profiling.observers(bundle, scopes, tmp, env))
        config.write_text(
            json.dumps(
                {"services": services, "volumes": volumes, "networks": {"default": {"internal": True}}}
            )
        )
        docker(*compose, "up", "-d", "--no-build", "--pull", "never", "--wait", "egress-proxy")
        assert docker("network", "inspect", "--format", "{{.Internal}}", project + "_default") == "true"
        for i, image_id in enumerate(ids, 1):
            name = "agent-worker" + str(i)
            docker(*compose, "up", "-d", "--no-build", "--pull", "never", "--no-deps", name)
            cid = docker(*compose, "ps", "-q", name)
            assert docker("inspect", "--format", "{{.Image}}", cid) == image_id
            if bundle:
                labels = json.loads(docker("inspect", "--format", "{{json .Config.Labels}}", cid))
                assert (labels["com.docker.compose.project"], labels["com.docker.compose.service"]) == (
                    scopes[i-1]["project"], scopes[i-1]["service"])
        router = actual["mini-router-worker1"]["image"]

        def drive(i):
            kind = ("copilot", "codex")[i - 1]
            name = "agent-worker" + str(i)
            title = actual["mini-router-worker" + str(i)]["environment"].get("ACP_SESSION_TITLE")
            summary = json.loads(
                docker(
                    "run",
                    "--rm",
                    "--name",
                    project + "-client" + str(i),
                    "--pull",
                    "never",
                    "--network",
                    "none",
                    "-v",
                    f"{project}_sock{i}:/sock:ro",
                    "-v",
                    f"{HERE}/channel.mjs:/app/smoke.mjs:ro",
                    *(["-e", f"ACP_SESSION_TITLE={title}"] if title else []),
                    "--entrypoint",
                    "node",
                    router,
                    "/app/smoke.mjs",
                    kind,
                    *(["profile"] if bundle else []),
                    timeout=120,
                )
            )
            ledger = docker(*compose, "exec", "-T", name, "cat", "/work/tool.ledger").splitlines()
            assert ledger == ["board_write"], (kind, ledger)
            service = actual[name]
            sources = {v["target"]: Path(v["source"]) for v in service["volumes"]}
            brief = sources["/opt/omcgitea/prompts/pbench-brief.md"].read_text().rstrip("\n")
            rendered = subprocess.check_output("envsubst", input=sources[topologies.AGENT_PROMPT].read_bytes(),
                                               env=service["environment"] | {"PATH": env["PATH"], "PBENCH_BRIEF": brief})
            assert docker(*compose, "exec", "-T", name, "sha256sum", "/work/AGENTS.md").split()[0] == hashlib.sha256(rendered).hexdigest()
            return summary | {"image_id": ids[i - 1], "executed_tools": ledger}

        with ThreadPoolExecutor(2) as pool:
            reports = list(pool.map(drive, (1, 2)))
        docker(*compose, "stop", "-t", "45", "agent-worker1", "agent-worker2", timeout=115)
        for i in (1, 2):
            cid = docker(*compose, "ps", "-aq", "agent-worker" + str(i))
            assert docker("inspect", "--format", "{{.State.ExitCode}}", cid) == "0"
        archive = docker(
            "run",
            "--rm",
            "--pull",
            "never",
            "--network",
            "none",
            "-v",
            f"{states[0]}:/state/agents/one:ro",
            "-v",
            f"{states[1]}:/state/agents/two:ro",
            "-v",
            f"{ROOT}/agent/archive.py:/check.py:ro",
            "python:3.13-slim",
            "python3",
            "-B",
            "-c",
            "import sys, pathlib;sys.path.insert(0,'/');import check; p=pathlib.Path('/state'); "
            "assert len(list(p.glob('agents/*/shutdown/*/manifest.json')))==2; assert not check.check(p);print('2/2 verified')",
        )
        if bundle:
            lifetime.close()
            # Only disposable directories created above. No host install or production store.
            subprocess.run(["sudo", "-n", "chown", "-hR", f"{os.getuid()}:{os.getgid()}", store, *states], check=True)
            from profile_check import verify
            verify(tmp, task, bundle, manager.returncode, reports)
        report = dict(
            project=project,
            pins=records,
            workers=reports,
            archives=archive,
            missing_image_rejected=True,
            external_model_calls=0,
        )
        (tmp / "result.json").write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps(report))
        print("result:", tmp / "result.json")
    except BaseException:
        if config.exists():
            with (tmp / "diagnostics.log").open("w") as f:
                subprocess.run(["docker", *compose, "logs", "--tail", "100"], env=env, stdout=f, stderr=f)
        print("diagnostics:", tmp, file=sys.stderr)
        raise
    finally:
        lifetime.close()
        for i in (1, 2):
            subprocess.run(
                ["docker", "rm", "-f", project + "-client" + str(i)], env=env, capture_output=True
            )
        if config.exists():
            docker(*compose, "down", "--volumes")
        for a in created:
            docker("image", "rm", a)


if __name__ == "__main__":
    if len(sys.argv) not in (4, 5):
        sys.exit("usage: run.py PROVISIONED_STORAGE_ROOT COPILOT_TEST_IMAGE CODEX_TEST_IMAGE [CANDIDATE_BUNDLE]")
    main(Path(sys.argv[1]).resolve(strict=True), *sys.argv[2:])
