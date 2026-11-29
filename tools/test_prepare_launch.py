"""Offline CLI integration: real generators/Compose, fake credentials, no engine or models."""
import concurrent.futures
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

BASE = Path(__file__).resolve().parents[2]
TASK = "jgm__pandoc.5caad90"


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
            "Agensh/scripts/launch_single_node.sh", "Agensh/tools/prepare_launch.py",
            "Agensh/tools/worker_profiling.py", "Agensh/agent/profiling.py",
            "Agensh/scripts/pbench_gen_env.sh", "Agensh/Makefile",
            "Agensh/tools/gen-compose-prod.py", "Agensh/tools/team_config.py", "Agensh/tools/llm/providers.py",
            "Agensh/docker/docker-compose.pbench.yml", "Agensh/config/teams/sol1-luna15/config.json",
        ):
            dest = self.root / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(BASE / name, dest)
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
test -d "$AGENSH_CODE_ROOT/Agensh" || exit 92
exec env HOME="$infra/home" DATA_ROOT="$infra/state" TRAJ_ROOT="${infra%/*}/runs/trajectories" AGENSH_STORAGE_ROOT="${infra%/*}" "$@"
''')
        helper.chmod(0o700)
        registry = self.root / "ProgramBench/src/programbench/data/tasks" / TASK
        registry.mkdir(parents=True)
        (registry / "task.yaml").touch()
        (registry / "tests.json").write_text('{"branches":{"suite":{"ignored":false}}}')
        blobs = self.storage / "datasets" / TASK / "tests"
        blobs.mkdir(parents=True)
        (blobs / "suite.tar.gz").touch()
        self.wrapper = self.infra / "bin/in-env"
        self.wrapper.write_text("#!/bin/sh\nexit 90\n")
        self.wrapper.chmod(0o700)

    def invoke(self, *args, token=True):
        env = {"PATH": os.environ["PATH"]}
        if token:
            env["LLM_UPSTREAM_TOKEN"] = "local-fixture-test-token"
        return subprocess.run([str(self.root / "Agensh/scripts/launch_single_node.sh"), "--team", "sol1-luna15", "--task", TASK,
                               "--minutes", "90", "--storage-root", str(self.storage), *args],
                              env=env, text=True, capture_output=True)

    def test_launcher_help_without_machine_configuration(self):
        (self.infra / "bin/workspace-env").unlink()
        help_text = subprocess.check_output(
            ["./scripts/launch_single_node.sh", "--help"], cwd=self.root / "Agensh", text=True,
        )
        self.assertIn("usage: launch_single_node.sh", help_text)
        self.assertIn("--prepare-only", help_text)
        self.assertIn("--storage-root", help_text)
        self.assertFalse((self.infra / "launches").exists())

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
                                 "--team", "sol1-luna15", "--task", TASK, "--minutes", "5",
                                 "--storage-root", "disk/alternative-store", "--prepare-only"],
                                cwd=self.storage.parents[1], env={"PATH": os.environ["PATH"],
                                "LLM_UPSTREAM_TOKEN": "fixture"}, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(list((self.infra / "launches").glob("*/launch.json"))), 1)

    def test_profile_only_affects_workers_and_never_opens_store_during_prepare(self):
        baseline = self.invoke("--prepare-only")
        self.assertEqual(baseline.returncode, 0, baseline.stderr)
        off = Path(baseline.stdout.splitlines()[0].removeprefix("Launch: "))
        self.assertNotIn("AGENSH_PROFILE_NAME", next(off.glob("generated/_gen-prod.*")).read_text())
        self.assertNotIn("profiler", json.loads((off / "launch.json").read_text()))
        self.assertNotEqual(self.invoke("--profile", "--prepare-only").returncode, 0)
        import hashlib
        bundle=self.infra/'tools/worker-profiler'; files={}
        for name in ('worker/agent-profiler','host/worker-observer','host/observer_manager.py','worker/plugin/hooks.json'):
            f=bundle/name;f.parent.mkdir(parents=True,exist_ok=True);f.write_bytes(b'fixture')
            files[name]=hashlib.sha256(f.read_bytes()).hexdigest()
        (bundle/'manifest.json').write_text(json.dumps({'version':2,'files':files}))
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
        (gen / "machine-overlay.yml").write_text("tampered")
        self.assertNotEqual(make("up").returncode, 0)
        base.unlink()
        self.assertNotEqual(make("down").returncode, 0)
        self.assertFalse(base.exists())

    def test_invalid_inputs_or_missing_credential_fail_closed(self):
        for args in [("--team", "../escape"), ("--minutes", "0"), ("--task", "unknown"),
                     ("--storage-root", str(self.root))]:
            self.assertNotEqual(self.invoke(*args, "--prepare-only").returncode, 0)
        self.assertFalse((self.infra / "launches").exists())
        self.assertNotEqual(self.invoke("--prepare-only", token=False).returncode, 0)
        self.assertFalse(any((self.infra / "launches").glob("*/launch.json")))

    def test_dispatch_without_running_live_services(self):
        # Replace *only this temporary workspace's* namespace wrapper.
        self.wrapper.write_text("""#!/bin/sh
case "$1:$2" in
  docker:image) printf 'sha256:%064d\\n' 0; exit 0 ;;
  docker:run) echo 'GitHub Copilot CLI 1.0.116-5.'; exit 0 ;;
  docker:network|ss:-H) exit 0 ;;
  env:*) printf '%s\\n' "$@" > "$HOME/dispatch"; exit 17 ;;
  *) exit 91 ;;
esac
""")
        result = self.invoke()
        self.assertEqual(result.returncode, 17, result.stderr)
        runtime, = (self.storage / "runs/trajectories").glob("*/worker-runtime.json")
        self.assertEqual(json.loads(runtime.read_text()), {
            "image": "omcgitea-agent-pandoc:test", "image_id": "sha256:" + "0"*64,
            "copilot_cli_version": "1.0.116-5"})
        dest = Path(result.stdout.splitlines()[0].removeprefix("Launch: "))
        argv = (self.infra / "home/dispatch").read_text().splitlines()
        self.assertEqual(argv[-2:], ["bash", "scripts/launch_single_node.sh"])
        self.assertIn(f"RUN_ID={dest.name}", argv)
        self.assertIn(f"ENV_DIR={dest}/profiles", argv)
        self.assertIn("HOURS=1.5", argv)
        self.assertNotIn("local-fixture-test-token", "\n".join(argv))


if __name__ == "__main__":
    unittest.main()
