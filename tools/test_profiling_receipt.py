import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from worker_profiling import report_measurements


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
                with self.assertRaisesRegex(ValueError, 'incomplete profiling'):
                    report_measurements(stores, ['w1'], 0, 0, '/unused')
                r = json.loads((task/'profiling-status.json').read_text())
                self.assertEqual(r['experiment_exit_code'], 0)
                self.assertFalse(r['complete'])
                self.assertEqual(manifest.read_text(), '{"status":"complete"}')
            (boot/'profiler.json').write_text('{"status":"complete","completed_connections":1}')
            with self.assertRaisesRegex(ValueError, 'incomplete profiling'):
                report_measurements(stores, ['w1'], 7, 0, '/unused')
            ref = {"session":"abc","provider":"copilot-cli","segment":"one"}
            receipt = {"status":"complete","completed_connections":1,"recordings":[ref]}
            (boot/'profiler.json').write_text(json.dumps(receipt))
            for answer in (ValueError("missing DB"), {"complete": False}):
                with patch("worker_profiling.verify_segment", side_effect=[answer]), self.assertRaises(ValueError):
                    report_measurements(stores, ['w1'], 0, 0, '/unused')
                r=json.loads((task/'profiling-status.json').read_text())
                self.assertTrue(r['recording_complete'])
                self.assertFalse(r['complete'])
            with patch("worker_profiling.verify_segment",return_value={"complete":True}):
                report_measurements(stores, ['w1'], 7, 0, '/unused')
            r = json.loads((task/'profiling-status.json').read_text())
            self.assertTrue(r['complete'])
            self.assertEqual(r['experiment_exit_code'], 7)
            boot2=task/'data-root/agents/w2/shutdown/other'
            boot2.mkdir(parents=True)
            (boot2/'manifest.json').write_text('{"status":"complete"}')
            (boot2/'profiler.json').write_text(json.dumps(receipt))
            with patch("worker_profiling.verify_segment",return_value={"complete":True}), self.assertRaisesRegex(ValueError,'task/w1, task/w2'):
                report_measurements(stores,['w1','w2'],0,0,'/unused')
