import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
from rubric_results import collect


class RubricReportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.record = {'checks': {'a': {'outcome': 'pass'}, 'b': {'outcome': 'fail'}}}

    def report(self, value, name='check_report.json'):
        (self.root / name).write_text(json.dumps(value))

    def test_named_dictionary_criteria_and_advisory_fail(self):
        self.report({'results': [self.record]})
        result = collect(self.root, 'check_report.json', {'a', 'b'}, 1)
        self.assertEqual(result['status'], 'COMPLETE')
        self.assertEqual(result['counts']['b']['FAIL'], 1)
        self.assertEqual(result['counts']['a']['PASS'], 1)

    def test_no_report_cannot_pass(self):
        self.assertTrue(collect(self.root, 'check_report.json', {'a'}, 1)['errors'])

    def test_missing_criteria_and_failed_judge_are_visible(self):
        self.report({'results': [self.record, {'error': 'failure'}, {'checks': {'a': {'outcome': 'pass'}}}]})
        result = collect(self.root, 'check_report.json', {'a', 'b'}, 3)
        self.assertEqual(result['records'], 3)
        self.assertEqual(result['complete_records'], 1)
        self.assertEqual(len(result['errors']), 2)

    def test_invalid_json_outcome_and_count_fail(self):
        (self.root / 'check_report.json').write_text('{')
        self.assertTrue(collect(self.root, 'check_report.json', {'a'}, 1)['errors'])
        self.report({'results': [{'checks': {'a': {'outcome': 'maybe'}}}]})
        result = collect(self.root, 'check_report.json', {'a'}, 2)
        self.assertEqual(result['complete_records'], 0)
        self.assertEqual(len(result['errors']), 2)

    def test_per_trial_analysis_not_double_counted(self):
        self.report({'results': [self.record]}, 'analysis.json')
        (self.root / 'trial').mkdir()
        (self.root / 'trial/analysis.json').write_text(json.dumps(self.record))
        result = collect(self.root, 'analysis.json', {'a', 'b'}, 1)
        self.assertEqual(result['records'], 1)
        self.assertFalse(result['errors'])

    def test_error_text_is_not_copied_into_public_summary(self):
        self.report({'results': [{'error': 'sensitive error detail'}]})
        result = collect(self.root, 'check_report.json', {'a'}, 1)
        self.assertNotIn('sensitive error detail', json.dumps(result))


if __name__ == '__main__':
    unittest.main()
