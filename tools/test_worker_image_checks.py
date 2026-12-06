"""Model-free failures at the worker image build/probe boundary."""
import importlib.util
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pbench_task import task_key


ROOT = Path(__file__).resolve().parents[1]

def load_fixture(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class LLMChecks(unittest.TestCase):
    def test_only_nonempty_and_matching_call_evidence_passes(self):
        compare = load_fixture('llm_evidence', 'tests/profiled_workers/llm_evidence.py').compare_calls
        call = [('request-1', 42)]
        for native, stored, expected in [
                ([], [], 'NOT_VERIFIED'), ([], call, 'FAIL'), (call, [], 'FAIL'),
                (call, [('other-id', 42)], 'FAIL'), (call, [('request-1', 41)], 'FAIL'),
                (call, call * 2, 'FAIL'), (call, call, 'PASS'),
                ([('id', None)], [('id', None)], 'FAIL'),
                ([('id', 0)], [('id', 0)], 'PASS')]:
            with self.subTest(native=native, stored=stored):
                self.assertEqual(compare(native, stored)['llm_status'], expected)


class WorkerBuildChecks(unittest.TestCase):
    def build(self, root, *, docker_run_rc=0, board=True, copilot=True):
        stub = root / "sudo"
        # No daemon: execute the builder's actual in-image shell check, with
        # only its two required inputs redirected to the temporary fixture.
        stub.write_text(f"#!{sys.executable}\n" + textwrap.dedent("""\
            import os, sys
            from pathlib import Path
            if sys.argv[1:3] in (['docker', 'image'], ['docker', 'build']):
                sys.exit(0)
            assert sys.argv[1:3] == ['docker', 'run']
            if int(os.environ['FAKE_RUN_RC']) and 'omcgitea-agent-bad-task-' in ' '.join(sys.argv):
                sys.exit(int(os.environ['FAKE_RUN_RC']))
            d = Path(os.environ['FIXTURE'])
            command = sys.argv[-1].replace('/opt/omcgitea/config/mcp.json.tmpl', str(d/'mcp.json'))
            command = command.replace('/usr/local/bin/copilot-wrapped', str(d/'copilot'))
            command = command.replace('/usr/local/cargo/registry/cache', str(d/'empty-cache'))
            os.execl('/bin/sh', 'sh', '-c', command)
            """))
        stub.chmod(0o700)
        (root / "mcp.json").write_text(json.dumps({"mcpServers": {"board": {}} if board else {}}))
        if copilot:
            (root / "copilot").touch(mode=0o700)
        env = dict(os.environ, PATH=f"{root}:{os.environ['PATH']}", TASKS="org__bad-task.a org__good-task.b",
                   JOBS="3", PBENCH_OUTPUT_DIR=str(root), FIXTURE=str(root), FAKE_RUN_RC=str(docker_run_rc))
        result = subprocess.run(["bash", ROOT / "scripts/pbench_build_pertask_images.sh"], env=env,
                                capture_output=True, timeout=15)
        rows = (root / "pertask-build/summary.txt").read_text().splitlines()
        return result.returncode, {row.split()[1].split(':')[0]: row.split()[0] for row in rows}

    def test_build_checks_exit_and_required_components(self):
        for args, expected in [
                ({}, ('OK', 'OK')),  # no optional clap cache
                ({"docker_run_rc": 42}, ('FAIL', 'OK')),
                ({"board": False}, ('FAIL', 'FAIL')),
                ({"copilot": False}, ('FAIL', 'FAIL'))]:
            with self.subTest(args=args), tempfile.TemporaryDirectory() as tmp:
                code, rows = self.build(Path(tmp), **args)
                self.assertEqual(tuple(rows['omcgitea-agent-' + task_key(t)]
                                       for t in ('org__bad-task.a', 'org__good-task.b')), expected)
                self.assertEqual(code == 0, 'FAIL' not in expected)


@unittest.skipUnless(sys.platform == "linux", "Linux worker image probe")
class WorkerProbeChecks(unittest.TestCase):
    def test_term_resistant_group_is_reaped_without_hanging_on_stdout(self):
        probe = load_fixture('probe_copilot', 'agent/probe_copilot.py')
        for stubborn_parent in (False, True):
            with self.subTest(stubborn_parent=stubborn_parent):
                child = ("import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);"
                         "print('ready',flush=True);time.sleep(5)")
                parent = ("import signal,subprocess,sys,time;"
                          + ("signal.signal(signal.SIGTERM,signal.SIG_IGN);" if stubborn_parent else "")
                          + f"subprocess.Popen([sys.executable,'-c',{child!r}]);time.sleep(5)")
                with subprocess.Popen([sys.executable, "-c", parent], start_new_session=True,
                                      stdout=subprocess.PIPE) as proc:
                    self.assertTrue(select.select([proc.stdout], [], [], 3)[0])
                    self.assertEqual(proc.stdout.readline(), b"ready\n")
                    start = time.monotonic()
                    probe.stop_probe(proc, grace=.15)
                    self.assertLess(time.monotonic()-start, 2)
                    self.assertEqual(proc.returncode, -signal.SIGKILL if stubborn_parent else -signal.SIGTERM)
                    # The descendant inherited the pipe. A surviving child would keep it open.
                    self.assertTrue(select.select([proc.stdout], [], [], 1)[0])
                    self.assertEqual(proc.stdout.read(1), b"")
