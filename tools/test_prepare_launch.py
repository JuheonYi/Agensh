"""Offline CLI integration: real generators/Compose, fake credentials, no engine or models."""
import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1]
TASK = "jgm__pandoc.5caad90"
DEFAULT_TEAM = "config/teams/sol1-luna15/config.json"
MIXED_TEAM = "config/teams/mixed-runtimes/config.json"


class LaunchTest(unittest.TestCase):
    def test_worker_version_is_measured_from_the_pinned_image_not_team_or_tag(self):
        from prepare_launch import pin_worker_image
        image_id = "sha256:" + "7a"*32
        with patch("prepare_launch.subprocess.check_output", side_effect=[
                image_id + "\n", "GitHub Copilot CLI 1.0.116-5.\nRun 'copilot update' to check for updates.\n",
        ]) as docker:
            runtime = pin_worker_image("example:work", {}, Path("/fixture"))
        self.assertEqual(runtime, {"image":"example:work", "image_id":image_id,
                                   "copilot_cli_version":"1.0.116-5"})
        self.assertIn(image_id, docker.call_args.args[0])
        self.assertNotIn("example:work", docker.call_args.args[0])
        with patch("prepare_launch.subprocess.check_output", side_effect=[image_id, "unknown runtime"]):
            with self.assertRaisesRegex(ValueError, "cannot identify"):
                pin_worker_image("example:work", {}, Path("/fixture"))

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "checkouts"
        self.storage = Path(tmp.name) / "disk" / "alternative-store"
        for name in (
            "Agensh/scripts/launch_single_node.sh", "Agensh/tools/prepare_launch.py", "Agensh/tools/pbench_task.py",
            "Agensh/config/teams/mixed-runtimes/config.json", "Agensh/tools/worker_runtimes.py",
            "Agensh/tools/worker_profiling.py", "Agensh/agent/profiling.py",
            "Agensh/scripts/pbench_gen_env.sh", "Agensh/Makefile",
            "Agensh/tools/gen-compose-prod.py", "Agensh/tools/team_config.py", "Agensh/tools/llm/providers.py",
            "Agensh/tools/topologies.py",
            "Agensh/docker/docker-compose.pbench.yml", "Agensh/config/teams/sol1-luna15/config.json",
        ):
            dest = self.root / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(SOURCE / Path(name).relative_to("Agensh"), dest)
        shutil.copytree(SOURCE / "prompts", self.root / "Agensh/prompts")
        self.infra = self.storage / ".infra"
        for name in ("tmp", "home", "bin", "config"):
            (self.infra / name).mkdir(parents=True)
        (self.infra / "config/launch.json").write_text(json.dumps({
            "AGENT_IMAGE_TAG": "test", "LLM_UPSTREAM": "http://fixture.invalid",
            "PBENCH_AGENT_BASE_URL": "http://egress-proxy:4180/v1",
        }))
        (self.infra / "config/compose.override.yml").write_text("services: {}\n")
        helper = self.infra / "bin/workspace-env"
        helper.write_text('''#!/bin/sh
infra=$(cd "$(dirname "$0")/.." && pwd)
cd "$AGENSH_SOURCE_ROOT" || exit 92
exec env HOME="$infra/home" DATA_ROOT="$infra/state" TRAJ_ROOT="${infra%/*}/runs/trajectories" AGENSH_STORAGE_ROOT="${infra%/*}" "$@"
''')
        helper.chmod(0o700)
        self.add_task(TASK)
        self.wrapper = self.infra / "bin/in-env"
        self.wrapper.write_text("#!/bin/sh\nexit 90\n")
        self.wrapper.chmod(0o700)

    def add_task(self, task):
        registry = self.root / "ProgramBench/src/programbench/data/tasks" / task
        registry.mkdir(parents=True)
        (registry / "task.yaml").touch()
        (registry / "tests.json").write_text('{"branches":{"suite":{"ignored":false}}}')
        blobs = self.storage / "datasets" / task / "tests"
        blobs.mkdir(parents=True)
        (blobs / "suite.tar.gz").touch()

    def invoke(self, *args, task=TASK, team_config=DEFAULT_TEAM, token=True, extra_env=None, cwd=None):
        env = {"PATH": os.environ["PATH"]}
        if token:
            env["LLM_UPSTREAM_TOKEN"] = "local-fixture-test-token"
        env.update(extra_env or {})
        team_args = [] if team_config is None else ["--team-config", str(team_config)]
        return subprocess.run([str(self.root / "Agensh/scripts/launch_single_node.sh"), *team_args, "--task", task,
                               "--minutes", "90", "--storage-root", str(self.storage), *args],
                              cwd=cwd or self.root / "Agensh", env=env, text=True, capture_output=True)

    def test_only_the_role_changes(self):
        # SHA-256 of every historical team prompt in f02d0ee, not of a second
        # copy produced by the new renderer.
        original = {
            "agents": "45ace4d595cfcf139d4f2021bbe2b933425d4518651b30493d3273d69f13bce0",
            "pbench-brief": "9f5fbae48e83763237d7f18bbf860bdfd944b8e46f9435f00559904f57619fd6",
            "task-brief": "b4a9ce567bd11fd70a8cad220076fb7295473d3cbb781a5f25cdc21fb699d202",
            "kickoff": "ae722bd1daf84c44f8c9d9884c598f180cfa92998fc06879867f9f82cfe312c6",
            "idle": "d4715047d462de60a02f40105207ba3547e36653d7eae68a3d99cc36e2f22a58",
            "deadline-45m": "539ce733bf16ad4b0edd6dd15e087f2bd72ac880ddca65e4560b8ea62bf76a57",
            "deadline-5m": "4517f74a74f41154c1f0a74f2e0167f1a60eb87a20d6ead19fcf7974cc89b2d6",
        }
        prompts = self.root / "Agensh/prompts"
        for key, digest in original.items():
            self.assertEqual(hashlib.sha256((prompts / f"{key}.txt").read_bytes()).hexdigest(), digest)
        base = (prompts / "agents.txt").read_bytes()
        peer = base.split(b"## The team\n\n", 1)[1].split(b" Your peer coders", 1)[0]
        env = dict(PATH=os.environ["PATH"], GITEA_ORG="pbench", PBENCH_WORKERS="3",
                   PBENCH_BRIEF=(prompts / "pbench-brief.txt").read_text().rstrip("\n"))
        raw_compose = []
        team = self.root / "role-team.json"
        team.write_text(json.dumps({"agents": [{"model": "gpt-6.1-sol"},
            {"count": 2, "model": "gpt-6-luna", "runtime": "codex", "route": "ghc"}]}))
        for topology in (None, "self-organized", "centralized"):
            result = self.invoke("--prepare-only", *(["--topology", topology] if topology else []), team_config=team)
            self.assertEqual(result.returncode, 0, result.stderr)
            launch = Path(result.stdout.splitlines()[0].removeprefix("Launch: "))
            plan = json.loads((launch / "topology.json").read_text())
            text = next(launch.glob("generated/_gen-prod.*.yml")).read_text()
            self.assertEqual(plan["name"], topology or "self-organized")
            for i in range(1, 4):
                agent = f"pbench-worker{i}"
                role = plan["roles"][agent]
                expected_role = ("coordinator" if i == 1 else "worker") if topology == "centralized" else "peer"
                self.assertEqual(role, expected_role)
                path = Path(plan["prompts"][role]["path"])
                def render(data):
                    return subprocess.check_output("envsubst", env=env | {"AGENT_NAME": agent}, input=data)
                actual = render(path.read_bytes())
                if role != "peer":
                    fragment = (prompts / "topologies/centralized" / f"{role}.txt").read_bytes().rstrip(b"\n")
                    self.assertEqual(actual.count(render(fragment)), 1)
                    actual = actual.replace(render(fragment), render(peer))
                    text = text.replace(json.dumps(str(path) + ":/opt/omcgitea/prompts/agents.md:ro"),
                                        "../prompts/agents.txt:/opt/omcgitea/prompts/agents.md:ro")
                else:
                    self.assertEqual(path, prompts / "agents.txt")
                self.assertEqual(actual, render(base))
            raw_compose.append(text)
        self.assertEqual(raw_compose[0], raw_compose[1])
        self.assertEqual(raw_compose[0], raw_compose[2])

    def test_topology_requires_a_known_role_span_and_a_team(self):
        single = self.root / "one.json"
        single.write_text('{"agents":[{"model":"gpt-6-luna"}]}')
        result = self.invoke("--prepare-only", "--topology", "centralized", team_config=single)
        self.assertIn("at least one worker", result.stderr)
        path = self.root / "Agensh/prompts/agents.txt"
        path.write_bytes(path.read_bytes() * 2)
        result = self.invoke("--prepare-only", "--topology", "centralized")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("exactly one original peer role", result.stderr)

    def test_unlisted_same_repo_names_select_distinct_workers_and_profiles(self):
        from pbench_task import profile_names
        tasks = ["astaxie__bat.17d1080", "sharkdp__bat.f822bd0"]
        keys = ["bat-db05285a11720ce8", "bat-d3d997bc1802ea3e"]
        for task in tasks:
            self.add_task(task)
        team = self.root / "hybrid.json"
        team.write_text(json.dumps({"agents": [{"model": "gpt-6-luna"},
                                               {"model": "gpt-6-luna", "runtime": "codex", "route": "ghc"}]}))
        res = self.invoke("--task", tasks[1], "--prepare-only", task=tasks[0], team_config=team)
        self.assertEqual(res.returncode, 0, res.stderr)
        launch = Path(res.stdout.splitlines()[0].removeprefix("Launch: "))
        meta = json.loads((launch / "launch.json").read_text())
        self.assertEqual(meta["tasks"], tasks)
        for i, (task, key) in enumerate(zip(tasks, keys)):
            profile = profile_names(task, meta["profile_suffix"]).name
            ef = (launch / "profiles" / (".env." + profile)).read_text().splitlines()
            self.assertIn(f"AGENT_IMAGE=omcgitea-agent-{key}:test", ef)
            self.assertIn(f"AGENT_IMAGE_CODEX=omcgitea-agent-{key}:test-codex", ef)
            self.assertIn(f"EDGE_HTTP_PORT={35000 + 10*i}", ef)
        self.assertEqual(len(meta["networks"]), 6)

    def test_task_overflow_does_not_spill_into_another_launch(self):
        extra = [f"org__task{i}.badcafe" for i in range(26)]
        for task in extra:
            self.add_task(task)
        res = self.invoke("--prepare-only", *(v for task in extra for v in ("--task", task)))
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("too many tasks for one launch port block", res.stderr)

    def test_launcher_help_without_machine_configuration(self):
        (self.infra / "bin/workspace-env").unlink()
        help_text = subprocess.check_output(
            ["./scripts/launch_single_node.sh", "--help"], cwd=self.root / "Agensh", text=True,
        )
        self.assertIn("usage: launch_single_node.sh", help_text)
        self.assertIn("--prepare-only", help_text)
        self.assertIn("--storage-root", help_text)
        self.assertIn("--team-config PATH", help_text)
        self.assertIn("--trajectory-dir PATH", help_text)
        self.assertFalse((self.infra / "launches").exists())

    def test_mixed_prepare_with_private_direct_gateway(self):
        self.assertNotEqual(self.invoke("--prepare-only", team_config=MIXED_TEAM).returncode, 0)
        key = self.infra / "direct-key"
        key.write_text("sk-offline-fixture-only")
        key.chmod(0o600)
        r = self.invoke("--prepare-only", team_config=MIXED_TEAM, extra_env={"OPENAI_API_KEY_FILE": str(key)})
        self.assertEqual(r.returncode, 0, r.stderr)
        launch = Path(r.stdout.splitlines()[0].removeprefix("Launch: "))
        self.assertFalse(any(key.read_text() in p.read_text() for p in launch.rglob("*") if p.is_file()))
        self.assertIn("openai-egress", next(launch.glob("generated/*.services")).read_text())

    def test_alternate_checkout_ignored_by_helper_is_rejected(self):
        extension = self.root / "Agensh-extension"
        (self.root / "Agensh").rename(extension)
        (self.root / "Agensh").mkdir()
        helper = self.infra / "bin/workspace-env"
        helper.write_text(helper.read_text().replace('cd "$AGENSH_SOURCE_ROOT"', 'cd "$AGENSH_CODE_ROOT/Agensh"'))
        result = subprocess.run([str(extension / "scripts/launch_single_node.sh"), "--team-config", DEFAULT_TEAM,
                                 "--task", TASK, "--minutes", "1", "--storage-root", str(self.storage), "--prepare-only"],
                                cwd=extension, env={"PATH": os.environ["PATH"]}, text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("refusing to run another checkout", result.stderr)
        self.assertFalse((self.infra / "launches").exists())

    def test_default_offline_needs_only_workspace_helper(self):
        self.wrapper.unlink()
        result = self.invoke("--prepare-only")
        self.assertEqual(result.returncode, 0, result.stderr)
        for args in ((), ("--helper-dir", str(self.infra / "bin"), "--prepare-only")):
            rejected = self.invoke(*args)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn("in-env", rejected.stderr)

    def test_direct_only_needs_no_legacy_gateway_or_credentials(self):
        config = self.root / "Agensh/config/teams/mixed-runtimes/config.json"
        config.write_text(
            json.dumps({"agents": [{"runtime": "codex", "route": "openai", "model": "gpt-5.4"}]})
        )
        machine = self.infra / "config/launch.json"
        machine.write_text(json.dumps({"AGENT_IMAGE_TAG": "test"}))
        overlay = "services:\n  egress-proxy: {cgroup_parent: private.slice}\n  mysql: {cgroup_parent: test.slice}\n"
        original = self.infra / "config/compose.override.yml"
        original.write_text(overlay)
        key = self.infra / "direct-key"
        key.write_text("sk-offline-fixture-only")
        key.chmod(0o600)
        failed = self.invoke("--prepare-only", team_config=MIXED_TEAM, token=False)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("OPENAI_API_KEY_FILE", failed.stderr)
        result = self.invoke("--prepare-only", team_config=MIXED_TEAM, token=False, extra_env={"OPENAI_API_KEY_FILE": str(key)})
        self.assertEqual(result.returncode, 0, result.stderr)
        launch = Path(result.stdout.splitlines()[0].removeprefix("Launch: "))
        generated = launch / "generated"
        services = next(generated.glob("*.services")).read_text().splitlines()
        self.assertIn("openai-egress", services)
        self.assertNotIn("egress-proxy", services)
        ef = next(launch.glob("profiles/.env.*"))
        profile = dict(l.split("=", 1) for l in ef.read_text().splitlines())
        for unused in (
            "PBENCH_LLM_UPSTREAM",
            "PBENCH_AGENT_BASE_URL",
            "UPSTREAM_AUTH_TOKEN",
            "ANTHROPIC_BASE_URL",
            "AZURE_AUTH_DIR",
        ):
            self.assertNotIn(unused, profile)
        self.assertEqual(original.read_text(), overlay)
        # Check the final machine overlay under the same --profile switch used by make up.
        merged = json.loads(
            subprocess.check_output(
                [
                    "docker",
                    "compose",
                    "-f",
                    str(next(generated.glob("_gen-prod.*.yml"))),
                    "-f",
                    str(generated / "pbench-overlay.yml"),
                    "-f",
                    str(generated / "machine-overlay.yml"),
                    "--env-file",
                    str(ef),
                    "--profile",
                    profile["PROFILE"],
                    "config",
                    "--format",
                    "json",
                ],
                env={"PATH": os.environ["PATH"], "DOCKER_HOST": "unix:///nonexistent/agensh-test.sock"},
            )
        )
        self.assertNotIn("egress-proxy", merged["services"])
        self.assertEqual(merged["services"]["mysql"]["cgroup_parent"], "test.slice")
        self.assertEqual(
            merged["services"]["agent-worker1"]["environment"]["WORKER_BASE_URL"],
            "http://openai-egress:4180/v1",
        )

    def test_ghc_only_requires_upstream_not_a_direct_api_key(self):
        config = self.root / "Agensh/config/teams/mixed-runtimes/config.json"
        config.write_text(
            json.dumps({"agents": [{"runtime": "codex", "route": "ghc", "model": "gpt-5.4"}]})
        )
        (self.infra / "config/compose.override.yml").write_text(
            "services:\n  openai-egress: {cgroup_parent: private.slice}\n"
        )
        machine = self.infra / "config/launch.json"
        machine.write_text(json.dumps({"AGENT_IMAGE_TAG": "test"}))
        self.assertIn("LLM_UPSTREAM", self.invoke("--prepare-only", team_config=MIXED_TEAM, token=False).stderr)
        machine.write_text(
            json.dumps({"AGENT_IMAGE_TAG": "test", "LLM_UPSTREAM": "http://fixture.invalid"})
        )
        self.assertIn("LLM_UPSTREAM_TOKEN", self.invoke("--prepare-only", team_config=MIXED_TEAM, token=False).stderr)
        result = self.invoke("--prepare-only", team_config=MIXED_TEAM)
        self.assertEqual(result.returncode, 0, result.stderr)
        launch = Path(result.stdout.splitlines()[0].removeprefix("Launch: "))
        services = next(launch.glob("generated/*.services")).read_text().splitlines()
        self.assertIn("egress-proxy", services)
        self.assertNotIn("openai-egress", services)

    def bundle(self, version, copilot=True):
        import hashlib
        root = self.infra / 'tools/worker-profiler'
        files = ['worker/agent-profiler', 'host/worker-observer', 'host/observer_manager.py']
        if copilot:
            files.extend(('worker/plugin/hooks.json', 'worker/plugin/.github/plugin/plugin.json'))
        for name in files:
            (root/name).parent.mkdir(parents=True, exist_ok=True)
            (root/name).write_bytes(b'fixture')
        (root/'manifest.json').write_text(json.dumps({
            'version': version, 'files': dict.fromkeys(files, hashlib.sha256(b'fixture').hexdigest())}))

    def test_profile_requires_capabilities_for_selected_workers_only(self):
        for version in (2, 3):
            self.bundle(version)
            res = self.invoke('--profile', '--prepare-only', team_config=MIXED_TEAM, token=False)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn('build the current v4 bundle', res.stderr)
            self.assertFalse((self.infra / 'launches').exists())
        team = self.root / 'agents.json'
        groups = [{'model': 'gpt-5.4', 'runtime': 'codex', 'route': 'ghc'}]
        for mixed in (False, True):
            if mixed:
                groups.append({'model':'gpt-5.4'})
            self.bundle(4, copilot=mixed)
            team.write_text(json.dumps({'agents':groups}))
            res = self.invoke('--profile', '--prepare-only', team_config=team)
            self.assertEqual(res.returncode, 0, res.stderr)
            launch = Path(res.stdout.splitlines()[0].removeprefix('Launch: '))
            compose = next(launch.glob('generated/_gen-prod.*.yml')).read_text()
            self.assertEqual(compose.count('AGENSH_PROFILE_NAME:'), len(groups))
            [store] = json.loads((launch/'launch.json').read_text())['profiler'].values()
            self.assertEqual(compose.count(f'{store}:/profiler'), len(groups))

    def test_explicit_helpers_do_not_fall_back_to_machine_bin(self):
        alt = self.root / "other-helpers"
        alt.mkdir()
        for name in ("workspace-env", "in-env"):
            (self.infra / "bin" / name).rename(alt / name)
        self.assertNotEqual(self.invoke("--prepare-only").returncode, 0)
        r = self.invoke("--helper-dir", str(alt), "--prepare-only")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotEqual(self.invoke("--helper-dir", str(self.root / "absent"), "--prepare-only").returncode, 0)
        (alt / "in-env").chmod(0o600)
        self.assertNotEqual(self.invoke("--helper-dir", str(alt), "--prepare-only").returncode, 0)

    def test_concurrent_prepare_isolated_and_private(self):
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: self.invoke("--prepare-only"), range(2)))
        manifests = []
        for res in results:
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertNotIn("local-fixture-test-token", res.stdout + res.stderr)
            dest = Path(res.stdout.splitlines()[0].removeprefix("Launch: "))
            manifest = json.loads((dest / "launch.json").read_text())
            self.assertEqual(dest.parent, self.infra / "launches")
            self.assertEqual(manifest["storage_root"], str(self.storage))
            profile = next(dest.glob("profiles/.env.*")).read_text().splitlines()
            self.assertIn(f"DATA_ROOT={self.infra}/state", profile)
            self.assertNotIn("local-fixture-test-token", (dest / "launch.json").read_text())
            self.assertTrue(manifest["prepare_only"])
            self.assertEqual(manifest["run_id"], dest.name)
            self.assertEqual(dest.stat().st_mode & 0o777, 0o700)
            for f in [*dest.glob("profiles/.env.*"), *dest.glob("generated/*")]:
                self.assertEqual(f.stat().st_mode & 0o777, 0o600)
            manifests.append(manifest)
        a, b = manifests
        self.assertNotEqual(a["profile_suffix"], b["profile_suffix"])
        for key in ("ports", "networks"):
            self.assertTrue(set(a[key]).isdisjoint(b[key]))
        self.assertFalse((self.root / "runs").exists())
        self.assertFalse((self.root / ".infra").exists())

    def test_relative_storage_root_from_callers_directory(self):
        result = subprocess.run([str(self.root / "Agensh/scripts/launch_single_node.sh"),
                                 "--team-config", str(self.root / "Agensh" / DEFAULT_TEAM), "--task", TASK, "--minutes", "5",
                                 "--storage-root", "disk/alternative-store", "--prepare-only"],
                                cwd=self.storage.parents[1], env={"PATH": os.environ["PATH"],
                                "LLM_UPSTREAM_TOKEN": "fixture"}, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(list((self.infra / "launches").glob("*/launch.json"))), 1)

    def test_explicit_config_relative_to_caller_preserves_frozen_team(self):
        source = self.root / "Agensh" / DEFAULT_TEAM
        caller = self.root / "caller"
        folder = caller / "comparison group"
        folder.mkdir(parents=True)
        relocated = folder / "sol-1-luna-15.json"
        shutil.copyfile(source, relocated)
        (folder / "config.json").write_text("{}")  # Must not be discovered or selected.

        snapshots = []
        for path, label in [(source, "sol1-luna15"), (relocated.relative_to(caller), relocated.stem)]:
            result = self.invoke("--prepare-only", team_config=path, cwd=caller)
            self.assertEqual(result.returncode, 0, result.stderr)
            launch = Path(result.stdout.splitlines()[0].removeprefix("Launch: "))
            manifest = json.loads((launch / "launch.json").read_text())
            self.assertEqual(manifest["team"], label)
            (snapshot,) = (launch / "generated").glob("team.*.json")
            data = json.loads(snapshot.read_text())
            self.assertEqual(data["input"], json.loads(source.read_text()))
            self.assertTrue(launch.name.startswith(data["team_slug"] + "_"))
            self.assertTrue(launch.name.endswith("_" + data["config_hash"]))
            snapshots.append(data)
        self.assertEqual(snapshots[0], snapshots[1])

    def test_team_selector_requires_one_json_file_not_a_name_or_directory(self):
        # Even a directory containing a valid config.json is not a file argument.
        folder = (self.root / "Agensh" / DEFAULT_TEAM).parent
        for path in (folder, "sol1-luna15", "missing.json"):
            result = self.invoke("--prepare-only", team_config=path)
            self.assertNotEqual(result.returncode, 0)
        old_flag = self.invoke("--team", DEFAULT_TEAM, "--prepare-only", team_config=None)
        self.assertNotEqual(old_flag.returncode, 0)
        duplicate = self.invoke("--team-config", DEFAULT_TEAM, "--prepare-only")
        self.assertIn("exactly one --team-config", duplicate.stderr)
        self.assertNotEqual(duplicate.returncode, 0)
        invalid = self.root / "not-a-team.json"
        invalid.write_text("{}")
        self.assertIn("nonempty agents list", self.invoke("--prepare-only", team_config=invalid).stderr)
        self.assertFalse((self.infra / "launches").exists())

    def test_profile_only_affects_workers_and_never_opens_store_during_prepare(self):
        baseline = self.invoke("--prepare-only")
        self.assertEqual(baseline.returncode, 0, baseline.stderr)
        off = Path(baseline.stdout.splitlines()[0].removeprefix("Launch: "))
        self.assertNotIn("AGENSH_PROFILE_NAME", next(off.glob("generated/_gen-prod.*")).read_text())
        self.assertNotIn("profiler", json.loads((off / "launch.json").read_text()))
        self.assertNotEqual(self.invoke("--profile", "--prepare-only").returncode, 0)
        self.bundle(4)
        result = self.invoke("--profile", "--prepare-only")
        self.assertEqual(result.returncode, 0, result.stderr)
        on = Path(result.stdout.splitlines()[0].removeprefix("Launch: "))
        meta = json.loads((on / "launch.json").read_text())
        store = self.storage / "runs/trajectories" / f"{TASK}.single-node.{on.name}" / "profiler"
        self.assertEqual(meta["profiler"], {TASK: str(store)})
        base = next(on.glob("generated/_gen-prod.*.yml")).read_text()
        self.assertEqual(base.count("AGENSH_PROFILE_NAME:"), 16)
        self.assertEqual(base.count(f"{store}:/profiler"), 16)
        self.assertEqual(len(list((on / "profiler-control" / TASK).iterdir())), 16)
        self.assertFalse(store.exists())

    def test_explicit_trajectory_dirs_only_change_archive_destination(self):
        self.bundle(4)
        runs = self.storage / "runs"
        for arg, root in [("trajectories/comparison", runs / "trajectories/comparison"),
                          (str(self.root / "other disk"), self.root / "other disk")]:
            with self.subTest(path=arg):
                result = self.invoke("--trajectory-dir", arg, "--profile", "--prepare-only")
                self.assertEqual(result.returncode, 0, result.stderr)
                launch = Path(result.stdout.splitlines()[0].removeprefix("Launch: "))
                meta = json.loads((launch / "launch.json").read_text())
                store = root / f"{TASK}.single-node.{launch.name}" / "profiler"
                self.assertEqual(launch.parent, self.infra / "launches")
                self.assertEqual(meta["storage_root"], str(self.storage))
                self.assertEqual(meta["trajectory_dir"], str(root))
                self.assertEqual(meta["profiler"], {TASK: str(store)})
                self.assertEqual(next(launch.glob("generated/_gen-prod.*.yml")).read_text().count(f"{store}:/profiler"), 16)
                self.assertFalse(root.exists())

    def test_invalid_trajectory_dir_fails_before_launch(self):
        not_a_dir = self.root / "file"
        not_a_dir.touch()
        for arg in ["../escape", str(not_a_dir)]:
            result = self.invoke("--trajectory-dir", arg, "--prepare-only")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("--trajectory-dir", result.stderr)
        self.assertFalse((self.infra / "launches").exists())

    def test_frozen_worker_start_stop_and_tampering(self):
        result = self.invoke("--prepare-only")
        self.assertEqual(result.returncode, 0, result.stderr)
        launch = Path(result.stdout.splitlines()[0].removeprefix("Launch: "))
        gen = launch / "generated"
        base = next(gen.glob("_gen-prod.*.yml"))
        profile = next((launch / "profiles").glob(".env.*")).name.removeprefix(".env.")
        original = base.stat()
        source = self.root / "Agensh"
        # A subsequent render in this checkout would now fail. Changing a
        # deployment overlay must not change what this profile actually uses.
        (source / "tools/gen-compose-prod.py").write_text("raise RuntimeError('RENDERED AGAIN')\n")
        (self.infra / "config/compose.override.yml").write_text("not the prepared overlay")
        env = dict(os.environ, ENV_DIR=str(launch / "profiles"), PBENCH_COMPOSE_DIR=str(gen),
                   PBENCH_FROZEN_COMPOSE="1", SUDO="echo", DATA_ROOT=str(self.infra / "state"))
        def make(*args):
            return subprocess.run(["make", "-s", f"PROFILE={profile}", *args],
                                  cwd=source, env=env, capture_output=True, text=True)
        self.assertIn("agent-worker16", make("compose-services").stdout.splitlines())
        for target in ("up", "up", "ps", "down", "bootstrap-rerun"):
            cmd = make(target)
            self.assertEqual(cmd.returncode, 0, cmd.stderr)
            self.assertIn(str(gen / "machine-overlay.yml"), cmd.stdout)
            if target in ("up", "bootstrap-rerun"):
                self.assertIn("--no-build --pull never", cmd.stdout)
                self.assertNotIn(" --build", cmd.stdout)
        self.assertEqual((original.st_ino, original.st_mtime_ns), (base.stat().st_ino, base.stat().st_mtime_ns))
        self.assertIn(" build", make("build").stdout)
        # A later edit to the checkout's peer prompt must not prevent teardown.
        with (source / "prompts/agents.txt").open("ab") as prompt:
            prompt.write(b"\n")
        down = make("down")
        self.assertEqual(down.returncode, 0, down.stderr)
        (gen / "machine-overlay.yml").write_text("tampered")
        self.assertNotEqual(make("up").returncode, 0)
        base.unlink()
        self.assertNotEqual(make("down").returncode, 0)
        self.assertFalse(base.exists())

    def test_invalid_inputs_or_missing_credential_fail_closed(self):
        for args in [("--minutes", "0"), ("--task", "unknown"),
                     ("--storage-root", str(self.root))]:
            self.assertNotEqual(self.invoke(*args, "--prepare-only").returncode, 0)
        self.assertFalse((self.infra / "launches").exists())
        self.assertNotEqual(self.invoke("--prepare-only", token=False).returncode, 0)
        self.assertFalse(any((self.infra / "launches").glob("*/launch.json")))

    def test_mixed_live_receipt_and_frozen_compose_use_separate_runtime_ids(self):
        config = self.root / "Agensh/config/teams/mixed-runtimes/config.json"
        config.write_text(
            json.dumps(
                {
                    "agents": [
                        {"model": "gpt-6.1-sol"},
                        {"runtime": "codex", "route": "ghc", "model": "gpt-6.1-sol"},
                    ]
                }
            )
        )
        self.wrapper.write_text("""#!/bin/sh
case "$1:$2:$3" in
  pwd:-P:) echo "$AGENSH_SOURCE_ROOT";;
  docker:image:inspect)
    case "$5:$6" in
      *Config.Labels*) echo '{"io.agensh.codex.cli-version":"0.172.0","io.agensh.codex.acp-version":"2.12.1"}';;
      *:omcgitea-agent-pandoc-0bd6eff649e67188:test-codex) printf 'sha256:%064d\\n' 2;;
      *) printf 'sha256:%064d\\n' 1;;
    esac;;
  docker:run:*) case "$*" in *copilot-wrapped*) echo 'GitHub Copilot CLI 1.0.116-5.';;
                              *) echo '{"cli":"0.172.0","acp":"2.12.1"}';; esac;;
  docker:network:ls|ss:-H:-ltn) :;;
  env:*) exit 17;;
  *) exit 91;;
esac
""")
        result = self.invoke(team_config=MIXED_TEAM)
        self.assertEqual(result.returncode, 17, result.stderr)
        (receipt_file,) = (self.storage / "runs/trajectories").glob("*/worker-runtime.json")
        receipt = json.loads(receipt_file.read_text())
        self.assertEqual(receipt["workers"], {"pbench-worker1": "copilot", "pbench-worker2": "codex"})
        self.assertEqual(receipt["actions_runner"], "copilot")
        a, b = [receipt["runtimes"][k]["image_id"] for k in ("copilot", "codex")]
        self.assertNotEqual(a, b)
        dest = Path(result.stdout.splitlines()[0].removeprefix("Launch: "))
        (ef,) = (dest / "profiles").glob(".env.*")
        (base,) = (dest / "generated").glob("_gen-prod.*.yml")
        conf = json.loads(
            subprocess.check_output(
                [
                    "docker",
                    "compose",
                    "-f",
                    str(base),
                    "-f",
                    str(dest / "generated/pbench-overlay.yml"),
                    "-f",
                    str(dest / "generated/machine-overlay.yml"),
                    "--env-file",
                    str(ef),
                    "config",
                    "--format",
                    "json",
                ],
                env=dict(
                    os.environ,
                    DOCKER_HOST="unix:///nonexistent/no-such-engine.sock",
                    AGENT_IMAGE="wrong:tag",
                    AGENT_IMAGE_CODEX="wrong:tag",
                ),
            )
        )
        self.assertEqual([conf["services"][f"agent-worker{i}"]["image"] for i in [1, 2]], [a, b])
        self.assertTrue(
            conf["services"]["act-runner"]["environment"]["GITEA_RUNNER_LABELS"].endswith("://" + a)
        )
        self.assertEqual(
            json.loads((dest / "launch.json").read_text())["codex_images"][
                "omcgitea-agent-pandoc-0bd6eff649e67188:test-codex"
            ]["image_id"],
            b,
        )

    def test_dispatch_without_running_live_services(self):
        # Replace *only this temporary workspace's* namespace wrapper.
        self.wrapper.write_text("""#!/bin/sh
case "$1:$2" in
  pwd:-P) printf '%s\\n' "$AGENSH_SOURCE_ROOT"; exit 0 ;;
  docker:image) printf 'sha256:%064d\\n' 0; exit 0 ;;
  docker:run) echo 'GitHub Copilot CLI 1.0.116-5.'; exit 0 ;;
  docker:network|ss:-H) exit 0 ;;
  env:*) printf '%s\\n' "$@" > "$HOME/dispatch"; exit 17 ;;
  *) exit 91 ;;
esac
""")
        result = self.invoke("--trajectory-dir", "archived/example")
        self.assertEqual(result.returncode, 17, result.stderr)
        trajectory_root = self.storage / "runs/archived/example"
        runtime, = trajectory_root.glob("*/worker-runtime.json")
        self.assertEqual(json.loads(runtime.read_text()), {
            "image": "omcgitea-agent-pandoc-0bd6eff649e67188:test", "image_id": "sha256:" + "0"*64,
            "copilot_cli_version": "1.0.116-5"})
        dest = Path(result.stdout.splitlines()[0].removeprefix("Launch: "))
        self.assertEqual(runtime.parent.name, f"{TASK}.single-node.{dest.name}")
        self.assertEqual(json.loads((runtime.parent / "launch.json").read_text()), {
            "run_id": dest.name, "tasks": [TASK], "minutes": 90, "storage_root": str(self.storage)})
        argv = (self.infra / "home/dispatch").read_text().splitlines()
        self.assertEqual(argv[-2:], ["bash", str(self.root / "Agensh/scripts/launch_single_node.sh")])
        self.assertIn(f"RUN_ID={dest.name}", argv)
        self.assertIn(f"TRAJ_ROOT={trajectory_root}", argv)
        self.assertIn(f"AGENT_CONFIG={self.root / 'Agensh' / DEFAULT_TEAM}", argv)
        self.assertIn(f"ENV_DIR={dest}/profiles", argv)
        self.assertIn("HOURS=1.5", argv)
        self.assertNotIn("local-fixture-test-token", "\n".join(argv))


if __name__ == "__main__":
    unittest.main()
