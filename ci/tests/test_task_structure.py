"""Behavioral regression for task-root structure classification."""
import contextlib
import io
import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
CHECK = ROOT / 'ci_checks/check-task-structure.py'
spec = importlib.util.spec_from_file_location('task_structure', CHECK)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class TaskStructureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_project_documented_layout_is_recognized(self):
        for name in module.FILES:
            (self.root / name).touch()
        for name in module.DIRECTORIES:
            (self.root / name).mkdir()
        for name in ['LICENSE.txt', 'NOTICE', 'CITATION.cff', 'DATA_LICENSE.md']:
            (self.root / name).touch()
        self.assertEqual(module.inspect(self.root), [])

    def test_root_build_files_fail(self):
        for name in module.BUILD_FILES:
            with self.subTest(name=name):
                path = self.root / name.replace('*', 'agent')
                path.touch()
                self.assertEqual(module.inspect(self.root)[0][0], 'FAIL')
                path.unlink()

    def test_root_debris_fails(self):
        for name in module.DEBRIS:
            with self.subTest(name=name):
                path = self.root / name.replace('*', 'module')
                path.touch()
                self.assertEqual(module.inspect(self.root)[0][0], 'FAIL')
                path.unlink()

    def test_language_sources_only_warn(self):
        for name in ['main.rs', 'Program.cs', 'main.go', 'Main.java', 'solver.f90', 'package.json', 'Cargo.toml']:
            (self.root / name).touch()
        findings = module.inspect(self.root)
        self.assertEqual(len(findings), 7)
        self.assertTrue(all(level == 'WARN' for level, _ in findings))
        result = subprocess.run([sys.executable, '-B', str(CHECK), str(self.root)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0)
        self.assertIn('WARN ', result.stdout)

    def test_nested_sources_and_build_files_are_not_classified(self):
        for directory in ['environment', 'tests', 'authoring']:
            child = self.root / directory
            child.mkdir()
            (child / 'Dockerfile').touch()
            (child / 'Main.java').touch()
        self.assertEqual(module.inspect(self.root), [])

    def test_known_directory_as_file_fails(self):
        (self.root / 'environment').touch()
        self.assertEqual(module.inspect(self.root), [('FAIL', 'environment: expected a directory')])

    def test_known_file_as_directory_fails(self):
        (self.root / 'instruction.md').mkdir()
        self.assertEqual(module.inspect(self.root), [('FAIL', 'instruction.md: expected a file')])

    def test_missing_task_fails(self):
        self.assertEqual(module.inspect(self.root / 'missing'), [('FAIL', 'not a task directory')])

    def test_exemptions_apply_only_to_baseline_tasks_not_fixtures(self):
        exceptions = self.root / 'exceptions'
        exceptions.mkdir()
        (exceptions / 'BASELINE_TASKS.txt').write_text('legacy\n')
        (exceptions / 'check-task-structure.txt').write_text('legacy  # tracked historical artifact\n')
        actual = module.Exemptions('check-task-structure', exceptions_dir=exceptions)
        for parent, expected in [('tasks', 0), ('test-tasks', 1)]:
            task = self.root / parent / 'legacy'
            task.mkdir(parents=True)
            (task / '.DS_Store').touch()
            output = io.StringIO()
            with self.subTest(parent=parent), patch.object(module, 'Exemptions', return_value=actual), contextlib.redirect_stdout(output):
                self.assertEqual(module.main([str(task)]), expected)
            self.assertIn('WARN ' if expected == 0 else 'FAIL ', output.getvalue())
            self.assertEqual('[exempt]' in output.getvalue(), expected == 0)

    def test_cli_propagates_failure_across_multiple_tasks(self):
        good = self.root / 'good'
        good.mkdir()
        bad = self.root / 'bad'
        bad.mkdir()
        (bad / '.DS_Store').touch()
        result = subprocess.run([sys.executable, '-B', str(CHECK), str(bad), str(good)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn('FAIL ', result.stdout)


if __name__ == '__main__':
    unittest.main()
