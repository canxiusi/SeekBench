"""Positive/negative repository fixtures for rubric/template drift."""
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'ci/review'))
from check_rubric_schema import inspect

TEMPLATE = 'schema_version="1.3"\n[agent]\ntimeout_sec=60.0\n'
RUBRIC = '''[[criteria]]
name = "task_toml_schema"
guidance = """Harbor task schema 1.3
Root: schema_version, agent.
[agent]: timeout_sec, allowed_hosts (optional).
"""
[[criteria]]
name = "resource_configuration"
guidance = "Template defaults: [agent].timeout_sec = 60.0."
'''


class RubricSchemaTests(unittest.TestCase):
    def fixture(self, template=TEMPLATE, rubric=RUBRIC):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'template.toml').write_text(template)
            (root / 'rubric.toml').write_text(rubric)
            return inspect(root / 'template.toml', root / 'rubric.toml')

    def test_consistent_fixture_with_optional_rubric_fields(self):
        self.assertEqual(self.fixture(), [])

    def test_added_template_field_is_caught(self):
        errors = self.fixture(template=TEMPLATE + 'user="nobody"\n')
        self.assertTrue(any('[agent].user' in error for error in errors))

    def test_stale_default_is_caught(self):
        errors = self.fixture(rubric=RUBRIC.replace('= 60.0', '= 120.0'))
        self.assertTrue(any('default' in error for error in errors))

    def test_schema_version_drift_is_caught(self):
        errors = self.fixture(rubric=RUBRIC.replace('schema 1.3', 'schema 1.2'))
        self.assertTrue(any('version' in error for error in errors))

    def test_removed_criterion_is_caught(self):
        self.assertTrue(self.fixture(rubric=RUBRIC.split('[[criteria]]')[0] + 'criteria=[]'))

    def test_shipped_template_and_rubric_agree(self):
        self.assertEqual(inspect(ROOT / 'task-template.toml', ROOT / 'rubrics/task-implementation.toml'), [])


if __name__ == '__main__':
    unittest.main()
