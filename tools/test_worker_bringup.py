"""Exercise the production Bash scheduler without Docker, credentials or models."""
from pathlib import Path
import os
import signal
import subprocess
import tempfile
import time
import unittest


LIB = Path(__file__).resolve().parents[1] / "scripts/lib_worker_bringup.sh"
PRELUDE = 'set -eu -o pipefail; source "$LIB"; log() { echo "$*" >&2; }; '


class BringupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.env = dict(os.environ, LIB=str(LIB), BASE=tmp.name)

    def bash(self, body):
        return subprocess.run(["bash", "-c", PRELUDE + body], env=self.env,
                              capture_output=True, text=True, timeout=15)

    def test_slow_worker_does_not_block_slots_or_duplicate_kickoffs(self):
        run = self.bash('''
            work() {
                echo "$EPOCHREALTIME" > "$BASE/start$1"
                if [[ $1 == 1 ]]; then sleep 3; fi
                echo "$2" >> "$BASE/posts$1"
                touch "$BASE/done$1"
            }
            bringup_run 3 1 3 10 work kickoff
        ''')
        self.assertEqual(run.returncode, 0, run.stderr)
        starts = [float((self.tmp/f"start{i}").read_text()) for i in range(1, 4)]
        self.assertTrue(all(.85 < b-a < 1.8 for a, b in zip(starts, starts[1:])), starts)
        self.assertLess(starts[2], (self.tmp/"done1").stat().st_mtime)
        self.assertTrue(all((self.tmp/f"posts{i}").read_text() == "kickoff\n" for i in range(1, 4)))

    def test_limit_failure_and_watchdog_are_independent(self):
        run = self.bash('''
            work() {
                # The first two occupy the only slots until one finishes.
                if [[ $1 == 3 && ! -e $BASE/done1 && ! -e $BASE/done2 ]]; then
                    touch "$BASE/overflow"
                fi
                sleep .25; touch "$BASE/done$1"; [[ $1 != 2 ]]
            }
            sleep 30 & watchdog=$!
            trap 'kill "$watchdog"; wait "$watchdog" || :' EXIT
            ! bringup_run 4 0 2 5 work
            kill -0 "$watchdog"; test -e "$BASE/done4"; test ! -e "$BASE/overflow"
        ''')
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("worker 2 activation failed", run.stderr)
        self.assertIn("kickoff receipts: 3/4", run.stderr)

    def test_timeout_is_not_success(self):
        run = self.bash('work() { sleep 3; touch "$BASE/late"; }; bringup_run 1 0 1 1 work')
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("timed out", run.stderr)
        self.assertFalse((self.tmp/"late").exists())

    def test_timeout_grace_does_not_block_other_slots_or_compress_submissions(self):
        for limit in (1, 3):
            with self.subTest(limit=limit):
                run = self.bash('''
                    work() {
                        echo "$EPOCHREALTIME" > "$BASE/start$1"
                        if [[ $1 == 1 ]]; then trap '' TERM; sleep 10; fi
                    }
                    bringup_run 3 1 ''' + str(limit) + ''' 1 work
                ''')
                self.assertEqual(run.returncode, 1, run.stderr)
                a, b, c = (float((self.tmp/f"start{i}").read_text()) for i in (1, 2, 3))
                self.assertGreaterEqual(c-b, .95, (a, b, c))
                if limit == 1:
                    self.assertGreaterEqual(b-a, 2.9, "terminating group lost its slot")
                else:
                    self.assertLess(b-a, 2.5, "a free slot waited for another group's KILL")

    def test_admission_delay_is_not_charged_to_the_following_interval(self):
        run = self.bash('''
            log() { if [[ $* == "submitting worker 1/2" ]]; then sleep 1.2; fi; }
            work() { echo "$EPOCHREALTIME" > "$BASE/start$1"; }
            bringup_run 2 1 2 5 work
        ''')
        self.assertEqual(run.returncode, 0, run.stderr)
        first, second = (float((self.tmp/f"start{i}").read_text()) for i in (1, 2))
        self.assertGreaterEqual(second-first, .95)

    def test_term_cancels_only_owned_descendants(self):
        body = '''
            sleep 30 & watchdog=$!
            trap 'kill -0 "$watchdog" && touch "$BASE/watchdog-alive"; kill "$watchdog"; wait "$watchdog" || :' EXIT
            work() { (sleep 1; touch "$BASE/leak") & touch "$BASE/started"; wait; }
            bringup_run 10 3 2 10 work
        '''
        with subprocess.Popen(["bash", "-c", PRELUDE + body], env=self.env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as p:
            for _ in range(100):
                if (self.tmp/"started").exists():
                    break
                time.sleep(.02)
            self.assertTrue((self.tmp/"started").exists())
            p.send_signal(signal.SIGTERM)
            _, err = p.communicate(timeout=6)
            self.assertEqual(p.returncode, 143, err)
        time.sleep(1)
        self.assertTrue((self.tmp/"watchdog-alive").exists())
        self.assertFalse((self.tmp/"leak").exists())


if __name__ == "__main__":
    unittest.main()
