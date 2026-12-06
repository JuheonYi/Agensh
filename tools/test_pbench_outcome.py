"""Run the real chain/driver against isolated runner and evaluator fixtures."""
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
TASK = "fixture__task.sha"
PROFILE = "pbench-single-node-task"


class OutcomeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.out = self.root / "out"
        self.snap = self.root / f"traj/{TASK}.single-node.test"
        self.rc = self.root / f"logs/pbench-{TASK}-single-node.test.rc"
        for f in ("scripts/pbench_chain.sh", "scripts/lib_launch.sh", "agent/archive.py"):
            target = self.repo / f
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT/f, target)
        (self.repo/"tools").symlink_to(ROOT/"tools", target_is_directory=True)
        bins = self.root / "bin"
        bins.mkdir()
        def script(path, body):
            path.write_text("#!/bin/sh\nset -eu\n" + body + "\n")
            path.chmod(0o700)
        # No real sudo, host port bind, Docker, model, git or ProgramBench.
        script(bins/"sudo", '''
            [ "$1" != -n ] || shift
            case "$1" in docker) test "$2" = info;; grep|mkdir|rsync|cp|mv|chown|find|python3) exec "$@";; *) exit 99;; esac''')
        script(bins/"python3", f'''
            if [ "$1" = - ] && [ "$#" = 2 ]; then cat >/dev/null; exit 0; fi
            exec "{sys.executable}" "$@"''')
        script(bins/"sleep", '[ "$1" != 60 ] || set -- .05; exec /bin/sleep "$@"')
        script(bins/"uv", '''
            echo eval >> "$SPY"; [ "$EVAL_RC" = 0 ] || exit "$EVAL_RC"
            echo '{"test_results":[{"status":"failed"}]}' > "$OUT_ROOT/$TASK/$TASK.eval.json"''')
        script(self.repo/"scripts/pbench_run.sh", '''
            echo run >> "$SPY"
            agent="$DATA_ROOT/$PROFILE/agents/fixture-worker1"
            mkdir -p "$OUT_DIR/$TASK" "$agent/home" "$agent/work"
            python3 -c 'import sys; from pathlib import Path; from agent import archive
a=Path(sys.argv[1]); archive.save(archive.begin(a),a/"home",a/"work")' "$agent"
            echo 'exit 0' > "$agent/work/compile.sh"
            tar -czf "$OUT_DIR/$TASK/submission.tar.gz" -C "$agent/work" compile.sh
            if [ "$BAD_EXPORT" = 1 ]; then touch "$OUT_DIR/$TASK/EXPORT_FAILED"; fi
            exit "$RUN_RC"''')
        (self.repo/"Makefile").write_text('clean:\n\t@rm -rf "$(DATA_ROOT)/$(PROFILE)"\n')
        (self.repo/(".env."+PROFILE)).write_text("EDGE_HTTP_PORT=30123\nEDGE_MM_PORT=30124\nORG_NAME=fixture\nPBENCH_WORKERS_PER_TEAM=1\n")
        self.spy = self.root / "calls"
        self.spy.touch()
        self.env = dict(PATH=f"{bins}:/usr/bin:/bin", HOME=str(self.root), TASK=TASK,
                        PROFILE=PROFILE, SUFFIX="single-node.test", TASKS_ENV=TASK,
                        TRAJ_ROOT=str(self.snap.parent), OUT_ROOT=str(self.out),
                        DATA_ROOT=str(self.root/"data"), PROGRAMBENCH_REPO=str(self.repo),
                        PBENCH_OUTPUT_DIR=str(self.rc.parent), SPY=str(self.spy),
                        RUN_RC="0", EVAL_RC="0", BAD_EXPORT="0", PYTHONDONTWRITEBYTECODE="1")

    def chain(self, phase, **env):
        return subprocess.run(["bash", "scripts/pbench_chain.sh"], cwd=self.repo,
                              env=self.env | env | {"PHASE": phase}, capture_output=True,
                              text=True, timeout=10)

    def calls(self):
        return self.spy.read_text().splitlines()

    def test_failed_run_stays_failed_on_resume_and_direct_eval(self):
        s = self.chain("both", RUN_RC="23")
        self.assertEqual(s.returncode, 23, s.stderr + s.stdout)
        self.assertTrue((self.snap/"out/RUN_FAILED").is_file())
        for phase in ("run", "eval", "both"):
            self.assertNotEqual(self.chain(phase).returncode, 0, phase)
        self.assertEqual(self.calls(), ["run"])

    def test_export_failure_overrides_zero_launcher_rc(self):
        self.assertNotEqual(self.chain("both", BAD_EXPORT="1").returncode, 0)
        self.assertEqual((self.snap/"run.rc").read_text(), "0\n")
        self.assertNotEqual(self.chain("eval").returncode, 0)
        self.assertEqual(self.calls(), ["run"])

    def test_success_survives_resume_and_scores_once_even_if_score_is_zero(self):
        s = self.chain("run")
        self.assertEqual(s.returncode, 0, s.stderr + s.stdout)
        self.assertEqual((self.snap/"run.rc").read_text(), "0\n")
        self.rc.unlink()  # the verified trajectory retains this run's result
        for phase in ("run", "eval", "both"):
            s = self.chain(phase)
            self.assertEqual(s.returncode, 0, s.stderr + s.stdout)
        self.assertEqual(self.calls(), ["run", "eval"])

    def test_missing_malformed_or_conflicting_evidence_does_not_rerun(self):
        self.assertEqual(self.chain("run").returncode, 0)
        sealed = self.snap/"run.rc"
        for live, snap in ((None, None), ("wat\n", "0\n"), ("0\n1\n", "0\n"), ("0\n", "23\n")):
            with self.subTest(live=live, snap=snap):
                for p, value in ((self.rc, live), (sealed, snap)):
                    if value is None:
                        p.unlink(missing_ok=True)
                    else:
                        p.write_text(value)
                for phase in ("run", "eval"):
                    self.assertNotEqual(self.chain(phase).returncode, 0)
        self.assertEqual(self.calls(), ["run"])

    def test_missing_submission_or_corrupt_snapshot_is_not_evaluable(self):
        self.assertEqual(self.chain("run").returncode, 0)
        archive = next((self.snap/"data-root").rglob("state.tar.gz"))
        archive.write_bytes(b"damaged")
        self.assertNotEqual(self.chain("eval").returncode, 0)
        (self.out/TASK/"submission.tar.gz").unlink()
        self.assertNotEqual(self.chain("both").returncode, 0)
        self.assertEqual(self.calls(), ["run"])

    def test_legacy_positive_rc_does_not_depend_on_profiler_coverage(self):
        self.assertEqual(self.chain("run").returncode, 0)
        (self.snap/"run.rc").unlink()
        (self.snap/"profiling-status.json").write_text('{"complete":false}')
        self.assertEqual(self.chain("eval").returncode, 0)
        self.assertEqual(self.calls(), ["run", "eval"])

    def test_export_marker_in_snapshot_alone_vetoes_eval(self):
        self.assertEqual(self.chain("run").returncode, 0)
        (self.snap/"out/EXPORT_FAILED").touch()
        for phase in ("run", "eval"):
            self.assertNotEqual(self.chain(phase).returncode, 0)
        self.assertEqual(self.calls(), ["run"])

    def test_missing_worker_is_not_hidden_by_remaining_valid_archives(self):
        self.assertEqual(self.chain("run").returncode, 0)
        # A frozen two-worker roster takes precedence over the current profile.
        from tools.team_config import load, write_snapshot
        members = self.root/"original-team.json"
        members.write_text('{"agents":[{"model":"gpt-5.4"},{"model":"gpt-5.4"}]}')
        write_snapshot(load(members), self.snap/"team_config.json")
        (self.snap/"data-root/agents/fixture-worker1").rename(self.snap/"data-root/agents/pbench-worker1")
        self.assertNotEqual(self.chain("eval").returncode, 0)
        self.assertEqual(self.calls(), ["run"])

    def test_salvage_unknown_preserves_data_and_verified_salvage_needs_no_inference(self):
        self.assertEqual(self.chain("run").returncode, 0)
        # Simulate interruption after the worker run, before snapshot completion.
        data = self.root/"data"/PROFILE
        (self.snap/"data-root").rename(data)
        shutil.rmtree(self.snap/"out")
        (self.snap/"run.rc").unlink()
        self.rc.unlink()
        self.assertNotEqual(self.chain("both").returncode, 0)
        self.assertTrue(data.is_dir())
        self.assertFalse((self.snap/"run.rc").exists())
        self.assertEqual(self.calls(), ["run"])
        self.rc.write_text("0\n")
        s = self.chain("both")
        self.assertEqual(s.returncode, 0, s.stderr + s.stdout)
        self.assertEqual(self.calls(), ["run", "eval"])

    def test_lone_log_is_an_attempt_not_permission_to_relaunch(self):
        self.rc.parent.mkdir()
        self.rc.with_suffix(".log").write_text("runner started")
        self.assertNotEqual(self.chain("both").returncode, 0)
        self.assertEqual(self.calls(), [])

    def test_evaluator_error_is_not_a_score_and_output_is_preserved(self):
        self.assertEqual(self.chain("run").returncode, 0)
        self.assertEqual(self.chain("eval", EVAL_RC="12").returncode, 12)
        self.assertTrue((self.out/TASK/"submission.tar.gz").is_file())
        self.assertFalse((self.out/f"{TASK}.single-node.test.archived").exists())

    def test_driver_waits_for_every_evaluation_and_returns_earlier_failure(self):
        # Make the last job succeed; waiting only for the last PID hides the failure.
        chain = self.repo/"scripts/pbench_chain.sh"
        chain.write_text('''#!/bin/sh
[ "$PHASE" = eval ] || exit 0
if [ "$TASKS_ENV" = fixture__one.sha ]; then exit 19; fi
/bin/sleep .1; echo joined >> "$SPY"; exit 0
''')
        self.rc.parent.mkdir()
        env = self.env | dict(ROOT=str(self.repo), MODE="single-node", HOURS="1",
                              TASKS="fixture__one.sha fixture__two.sha", RUN_ID="test")
        s = subprocess.run(["bash", "-c", "source scripts/lib_launch.sh; run_chain"],
                           cwd=self.repo, env=env, capture_output=True, text=True, timeout=5)
        self.assertEqual(s.returncode, 19, s.stderr + s.stdout)
        self.assertEqual(self.calls(), ["joined"])


if __name__ == "__main__":
    unittest.main()
