"""Exercise static limit checks with valid and invalid explicit verifier overrides."""
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SOURCE = (ROOT / 'ci_checks/test-tasks/pass-static-minimal/task.toml').read_text()


class ResourceFieldTests(unittest.TestCase):
    def check(self, text):
        with tempfile.TemporaryDirectory() as temp:
            task = Path(temp) / 'pass-static-minimal'
            task.mkdir()
            (task / 'task.toml').write_text(text)
            return subprocess.run(['sh', str(ROOT / 'ci_checks/check-task-fields.sh'), str(task)],
                                  text=True, capture_output=True)

    def test_valid_limits_and_omitted_verifier_overrides(self):
        for text in (SOURCE, SOURCE.split('[verifier.environment]')[0]):
            result = self.check(text)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_partial_verifier_table_is_rejected_by_static_and_execution(self):
        before, after = SOURCE.split('[verifier.environment]', 1)
        text = before + '[verifier.environment]' + after.replace('memory_mb = 1024\n', '')
        self.assertEqual(self.check(text).returncode, 1)
        with tempfile.TemporaryDirectory() as temp:
            task = Path(temp)
            (task / 'task.toml').write_text(text)
            result = subprocess.run([sys.executable, '-B', str(ROOT / 'ci/lib/cilib.py'), 'taskinfo', str(task)],
                                    text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('omits explicit resources: memory_mb', result.stderr)
            self.assertEqual(result.stdout, '')

    def test_nonfinite_or_invalid_explicit_limits_are_refused(self):
        for value in ('inf', 'nan', '0', '-1', 'true'):
            for section, field, original in (('agent', 'timeout_sec', '3600.0'),
                    ('verifier.environment', 'cpus', '1'),
                    ('verifier.environment', 'memory_mb', '1024'),
                    ('verifier.environment', 'storage_mb', '2048'),
                    ('verifier.environment', 'build_timeout_sec', '600.0')):
                with self.subTest(value=value, section=section, field=field):
                    before, after = SOURCE.split('['+section+']', 1)
                    text = before + '['+section+']' + after.replace(field+' = '+original, field+' = '+value, 1)
                    result = self.check(text)
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn('['+section+'].'+field, result.stdout)


if __name__ == '__main__':
    unittest.main()
