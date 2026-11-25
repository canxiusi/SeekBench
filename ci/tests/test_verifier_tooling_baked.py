"""Literal runtime tooling policy without executing any task code."""
import contextlib
import importlib.util
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
CHECK = ROOT / 'ci_checks/check-verifier-tooling-baked.py'
spec = importlib.util.spec_from_file_location('verifier_tooling_baked', CHECK)
checker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checker)


class VerifierToolingBakedTests(unittest.TestCase):
    def test_explicit_network_tooling_installs_fail(self):
        for command in (
            'pip install pytest==8.3.5', 'pip3 install "pytest-json-ctrf==0.3.5"',
            '/opt/venv/bin/python3 -m pip install pytest',
            'uv pip install pytest', 'uv tool install pytest',
            'uvx --with pytest python grade.py', 'uv run --with=pytest python grade.py',
            'uvx -w pytest-json-ctrf python grade.py', 'uvx pytest==8.3.5',
            'uv tool install PYTEST_JSON_CTRF==0.3.5',
            'pip install -r app.lock;pip install pytest',
            'pip install --no-index pytest --find-links https://example.org/wheels',
            'pip install --find-links /wheels pytest',
            'if true;then pip install pytest;fi',
            'PYTHONPATH=/judge env python -m pip install pytest',
            'pip install \\\n  "pytest[testing]==8.3.5" # pinned still fetches at runtime',
        ):
            with self.subTest(command=command):
                self.assertTrue(checker.findings(command))

    def test_comments_text_and_heredoc_bodies_are_not_commands(self):
        for command in (
            '# pip install pytest', 'echo "pip install pytest"',
            "printf '%s' 'uvx --with pytest'", 'true # pip install pytest',
            "cat <<'EXAMPLE'\npip install pytest\nEXAMPLE",
            "python3 - <<'PY_CODE'\nprint('pip install pytest')\nPY_CODE",
            "cat <<-EXAMPLE\n\tpip install pytest\n\tEXAMPLE",
        ):
            with self.subTest(command=command):
                self.assertEqual(checker.findings(command), [])
        self.assertTrue(checker.findings('cat <<EOF\nexample\nEOF\npip install pytest'))

    def test_offline_and_sdk_workflows_remain_allowed(self):
        for command in (
            'pip install --no-index --find-links /wheels pytest==8.3.5',
            'uv pip install --offline pytest==8.3.5',
            'uv --offline run --with pytest python grade.py',
            'uvx --offline pytest==8.3.5',
            'pip install --no-index /wheels/pytest-8.3.5-py3-none-any.whl',
            'pip install ./local-project', 'pip install -r requirements-judge.lock',
            'pip install stripe==12.0.0', 'npm ci --offline',
            'python -m pytest /tests', 'pytest --version', 'pip show install pytest',
            'uv run python grade.py --with pytest',
            'pip install --target pytest stripe==12.0.0',
            'uvx --with stripe python grade.py',
        ):
            with self.subTest(command=command):
                self.assertEqual(checker.findings(command), [])

    def test_offline_flag_cannot_hide_a_separate_network_command(self):
        found = checker.findings('pip install --no-index pytest;pip install pytest-json-ctrf')
        self.assertEqual(found, [(1, 'pytest-json-ctrf')])

    def test_separate_mode_only_and_cli_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            task = Path(directory)
            (task / 'tests').mkdir()
            (task / 'tests/test.sh').write_text('pip install pytest==8.3.5\n')
            for mode, expected in (('separate', 1), ('shared', 0)):
                (task / 'task.toml').write_text(f'[verifier]\nenvironment_mode="{mode}"\n')
                result = subprocess.run([sys.executable, '-B', str(CHECK), str(task)],
                                        text=True, capture_output=True)
                self.assertEqual(result.returncode, expected, result.stderr)
                if expected:
                    self.assertIn('FAIL ', result.stdout)
                    self.assertIn('tests/test.sh:1', result.stdout)

    def test_shared_exemption_reporting_contract(self):
        fixture = ROOT / 'ci_checks/test-tasks/fail-static-verifier-tooling-baked'
        output = io.StringIO()
        with patch.object(checker, 'Exemptions') as exemptions, contextlib.redirect_stdout(output):
            exemptions.return_value.reason.return_value = 'test-only reason'
            self.assertEqual(checker.main([str(fixture)]), 0)
            exemptions.assert_called_once_with('check-verifier-tooling-baked')
            exemptions.return_value.reason.assert_called_with(str(fixture), 'tests/test.sh')
        self.assertIn('WARN ', output.getvalue())
        self.assertIn('[exempt] test-only reason', output.getvalue())

    def test_checked_in_positive_and_negative_fixtures(self):
        fixtures = ROOT / 'ci_checks/test-tasks'
        self.assertEqual(checker.check(fixtures / 'pass-static-minimal'), [])
        self.assertTrue(checker.check(fixtures / 'fail-static-verifier-tooling-baked'))


if __name__ == '__main__':
    unittest.main()
