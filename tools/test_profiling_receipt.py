import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from worker_profiling import report_measurements
from prepare_launch import profiled_exit_code
from contextlib import redirect_stderr
from io import StringIO


class MeasurementReceiptTest(unittest.TestCase):
    def test_native_archive_and_profiler_have_independent_outcomes(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = Path(tmp)/'task'
            boot = task/'data-root/agents/w1/shutdown/boot'
            boot.mkdir(parents=True)
            manifest = boot/'manifest.json'
            manifest.write_text('{"status":"complete"}')
            stores = {'task': str(task/'profiler')}
            for receipt in (None, 'not json', '{"status":"pending"}', '{"status":"incomplete"}'):
                if receipt: (boot/'profiler.json').write_text(receipt)
                report_measurements(stores, {'w1':'copilot-cli'}, 0, 0, '/unused')
                r = json.loads((task/'profiling-status.json').read_text())
                self.assertEqual(r['experiment_exit_code'], 0)
                self.assertFalse(r['complete'])
                self.assertEqual(manifest.read_text(), '{"status":"complete"}')
            (boot/'profiler.json').write_text('{"status":"complete","completed_connections":1}')
            report_measurements(stores, {'w1':'copilot-cli'}, 7, 0, '/unused')
            ref = {"session":"abc","provider":"copilot-cli","segment":"one"}
            receipt = {"status":"complete","completed_connections":1,"recordings":[ref]}
            (boot/'profiler.json').write_text(json.dumps(receipt))
            with patch("worker_profiling.verify_segment") as verifier:
                report_measurements(stores, {'w1': 'codex'}, 0, 0, '/unused')
            verifier.assert_not_called()
            for answer in (ValueError("missing DB"), {"complete": False}):
                with patch("worker_profiling.verify_segment", side_effect=[answer]):
                    report_measurements(stores, {'w1':'copilot-cli'}, 0, 0, '/unused')
                r=json.loads((task/'profiling-status.json').read_text())
                self.assertTrue(r['recording_complete'])
                self.assertFalse(r['complete'])
            with patch("worker_profiling.verify_segment",return_value={"complete":True}):
                report_measurements(stores, {'w1':'copilot-cli'}, 7, 0, '/unused')
            r = json.loads((task/'profiling-status.json').read_text())
            self.assertTrue(r['complete'])
            self.assertEqual(r['experiment_exit_code'], 7)
            boot2=task/'data-root/agents/w2/shutdown/other'
            boot2.mkdir(parents=True)
            (boot2/'manifest.json').write_text('{"status":"complete"}')
            (boot2/'profiler.json').write_text(json.dumps(receipt))
            with patch("worker_profiling.verify_segment", return_value={"complete":True}):
                result = report_measurements(stores, {'w1':'copilot-cli','w2':'copilot-cli'}, 0, 0, '/unused')
            self.assertFalse(result['task']['recording_verified'])
            for rows in result['task']['workers'].values():
                self.assertEqual(rows[0]['coverage'][0]['error'], 'session claimed by multiple workers')

    def test_exit_policy_does_not_confuse_coverage_with_launch_failure(self):
        base = dict(complete=False, recording_verified=True, recording_complete=True, observer_exit_code=0)
        for extra, experiment, code, message in [
            ({}, 0, 1, 'partial measurement coverage'), ({}, 7, 7, 'experiment exit 7'),
            ({'recording_complete':False}, 0, 1, 'recording incomplete'),
            ({'recording_verified':False}, 0, 1, 'verification failed'),
            ({'observer_exit_code':3}, 0, 1, 'observer exited 3'),
            ({'complete':True}, 0, 0, ''), ({'complete':True}, 7, 7, ''),
        ]:
            with self.subTest(extra=extra, experiment=experiment), redirect_stderr(StringIO()) as err:
                self.assertEqual(profiled_exit_code(experiment, {'task':base | extra}), code)
                self.assertIn(message, err.getvalue())
                self.assertNotIn('preparation failed', err.getvalue())
