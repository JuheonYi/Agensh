"""Offline CLI integration: real generators/Compose, fake credentials, no engine or models."""
import concurrent.futures
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parents[1]
TASK = "jgm__pandoc.5caad90"


class LaunchTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "checkouts"
        self.storage = Path(tmp.name) / "disk" / "alternative-store"
        for name in (
            "Agensh/scripts/launch_single_node.sh", "Agensh/tools/prepare_launch.py",
            "Agensh/config/teams/mixed-runtimes/config.json",
            "Agensh/tools/worker_runtimes.py", "Agensh/scripts/pbench_gen_env.sh", "Agensh/Makefile",
            "Agensh/tools/gen-compose-prod.py", "Agensh/tools/team_config.py", "Agensh/tools/llm/providers.py",
            "Agensh/docker/docker-compose.pbench.yml", "Agensh/config/teams/sol1-luna15/config.json",
        ):
            dest = self.root / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(SOURCE / Path(name).relative_to("Agensh"), dest)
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
exec env HOME="$infra/home" DATA_ROOT="$infra/state" AGENSH_STORAGE_ROOT="${infra%/*}" "$@"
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

    def invoke(self, *args, token=True, extra_env=None):
        env = {"PATH": os.environ["PATH"]}
        if token:
            env["LLM_UPSTREAM_TOKEN"] = "local-fixture-test-token"
        env.update(extra_env or {})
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

    def test_mixed_prepare_with_private_direct_gateway(self):
        args = ("--team", "mixed-runtimes", "--prepare-only")
        self.assertNotEqual(self.invoke(*args).returncode, 0)
        key = self.infra / "direct-key"
        key.write_text("sk-offline-fixture-only")
        key.chmod(0o600)
        r = self.invoke(*args, extra_env={"OPENAI_API_KEY_FILE": str(key)})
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
        result = subprocess.run([str(extension / "scripts/launch_single_node.sh"), "--team", "sol1-luna15",
                                 "--task", TASK, "--minutes", "1", "--storage-root", str(self.storage), "--prepare-only"],
                                env={"PATH": os.environ["PATH"]}, text=True, capture_output=True)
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
        args = ("--team", "mixed-runtimes", "--prepare-only")
        failed = self.invoke(*args, token=False)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("OPENAI_API_KEY_FILE", failed.stderr)
        result = self.invoke(*args, token=False, extra_env={"OPENAI_API_KEY_FILE": str(key)})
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
        args = ("--team", "mixed-runtimes", "--prepare-only")
        (self.infra / "config/compose.override.yml").write_text(
            "services:\n  openai-egress: {cgroup_parent: private.slice}\n"
        )
        machine = self.infra / "config/launch.json"
        machine.write_text(json.dumps({"AGENT_IMAGE_TAG": "test"}))
        self.assertIn("LLM_UPSTREAM", self.invoke(*args, token=False).stderr)
        machine.write_text(
            json.dumps({"AGENT_IMAGE_TAG": "test", "LLM_UPSTREAM": "http://fixture.invalid"})
        )
        self.assertIn("LLM_UPSTREAM_TOKEN", self.invoke(*args, token=False).stderr)
        result = self.invoke(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        launch = Path(result.stdout.splitlines()[0].removeprefix("Launch: "))
        services = next(launch.glob("generated/*.services")).read_text().splitlines()
        self.assertIn("egress-proxy", services)
        self.assertNotIn("openai-egress", services)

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
                                 "--team", "sol1-luna15", "--task", TASK, "--minutes", "5",
                                 "--storage-root", "disk/alternative-store", "--prepare-only"],
                                cwd=self.storage.parents[1], env={"PATH": os.environ["PATH"],
                                "LLM_UPSTREAM_TOKEN": "fixture"}, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(list((self.infra / "launches").glob("*/launch.json"))), 1)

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
  pwd:-P) printf '%s\\n' "$AGENSH_SOURCE_ROOT"; exit 0 ;;
  docker:image|docker:network|ss:-H) exit 0 ;;
  env:*) printf '%s\\n' "$@" > "$HOME/dispatch"; exit 17 ;;
  *) exit 91 ;;
esac
""")
        result = self.invoke()
        self.assertEqual(result.returncode, 17, result.stderr)
        dest = Path(result.stdout.splitlines()[0].removeprefix("Launch: "))
        argv = (self.infra / "home/dispatch").read_text().splitlines()
        self.assertEqual(argv[-2:], ["bash", str(self.root / "Agensh/scripts/launch_single_node.sh")])
        self.assertIn(f"RUN_ID={dest.name}", argv)
        self.assertIn(f"ENV_DIR={dest}/profiles", argv)
        self.assertIn("HOURS=1.5", argv)
        self.assertNotIn("local-fixture-test-token", "\n".join(argv))


if __name__ == "__main__":
    unittest.main()
