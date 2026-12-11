"""A code-only checkout must not produce a green full task sweep without data."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT=Path(__file__).resolve().parents[2]


class StaticSweepInputTests(unittest.TestCase):
    def test_no_dataset_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/'ci_checks').mkdir()
            script=root/'ci_checks/run_all.sh'
            shutil.copyfile(ROOT/'ci_checks/run_all.sh',script)
            completed=subprocess.run(['bash',str(script)],capture_output=True,text=True)
            self.assertEqual(completed.returncode,2)
            self.assertIn('No task directories',completed.stderr)

    def test_no_checks_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/'ci_checks').mkdir()
            (root/'tasks/example').mkdir(parents=True)
            script=root/'ci_checks/run_all.sh'
            shutil.copyfile(ROOT/'ci_checks/run_all.sh',script)
            completed=subprocess.run(['bash',str(script)],capture_output=True,text=True)
            self.assertEqual(completed.returncode,2)
            self.assertIn('No check scripts',completed.stderr)

    def test_regression_reports_mismatch_without_shell_syntax_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/'ci_checks'
            fixture=root/'test-tasks/fail-static-fixture';fixture.mkdir(parents=True)
            (fixture/'EXPECT').write_text('check-fixture\n')
            script=root/'test-tasks/run_regression.sh'
            shutil.copyfile(ROOT/'ci_checks/test-tasks/run_regression.sh',script)
            check=root/'check-fixture.sh'
            check.write_text('exit 0\n')
            completed=subprocess.run(['bash',str(script)],capture_output=True,text=True)
            self.assertEqual(completed.returncode,1)
            self.assertIn('expected FAIL, got pass',completed.stdout)
            self.assertEqual(completed.stderr,'')
            check.write_text('exit 1\n')
            completed=subprocess.run(['bash',str(script)],capture_output=True,text=True)
            self.assertEqual(completed.returncode,0)
            check.unlink()
            completed=subprocess.run(['bash',str(script)],capture_output=True,text=True)
            self.assertEqual(completed.returncode,2)


if __name__=='__main__':
    unittest.main()
