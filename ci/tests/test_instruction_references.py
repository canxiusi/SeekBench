import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'ci_checks' / f'check-{name}.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


absolute = load('task-absolute-path')
references = load('test-file-references')


class InstructionReferenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.task = Path(self.temp.name)
        for directory in ('tests/verifier', 'solution', 'environment/workspace'):
            (self.task / directory).mkdir(parents=True)
        (self.task / 'instruction.md').write_text('Implement the service in /app.')
        (self.task / 'tests/verifier/grade.py').write_text('from pathlib import Path\nx = Path("/app/report.json")\n')
        (self.task / 'solution/solve.sh').write_text('echo result > /app/report.json\n')

    def test_paths_are_complete_tokens_and_urls_are_not_files(self):
        text = '`/app/report.json` https://host/data/input.csv ./report.json ../out.csv data/file.json'
        self.assertEqual([p for p, _ in absolute.references(text)],
                         ['/app/report.json', './report.json', '../out.csv', 'data/file.json'])

    def test_versions_domains_and_suffix_literals_are_not_paths(self):
        self.assertEqual(list(absolute.references('v1.2.3 example.com .json .csv')), [])

    def test_custom_grader_and_unquoted_shell_redirection(self):
        self.assertEqual(references.missing_references(self.task), ['report.json'])

    def test_explicit_workspace_document_delegation(self):
        (self.task / 'instruction.md').write_text('Follow `/app/README.md`.')
        (self.task / 'environment/workspace/README.md').write_text('Write `report.json`.')
        self.assertEqual(references.missing_references(self.task), [])

    def test_hidden_docs_and_substrings_do_not_satisfy_contract(self):
        (self.task / 'instruction.md').write_text('Write `old-report.json` or `report.json.bak`.')
        (self.task / 'tests/README.md').write_text('report.json')
        self.assertEqual(references.missing_references(self.task), ['report.json'])

    def test_comments_docstrings_and_dynamic_paths_are_not_evidence(self):
        (self.task / 'tests/verifier/grade.py').write_text(
            '"""report.json"""\n# report.json\nx = f"{name}/report.json"\n')
        self.assertEqual(references.missing_references(self.task), [])

    def test_trusted_oracle_and_verifier_outputs_are_excluded(self):
        (self.task / 'tests/verifier/grade.py').write_text('x="/logs/verifier/report.json"\n')
        oracle = self.task / 'tests/verifier/oracle'
        oracle.mkdir()
        (oracle / 'implementation.py').write_text('x="report.json"\n')
        self.assertEqual(references.missing_references(self.task), [])

    def test_heuristic_cli_warns_without_failing(self):
        (self.task / 'instruction.md').write_text('Use `input.csv`.')
        for check in ('task-absolute-path', 'test-file-references'):
            result = subprocess.run([sys.executable, '-B', str(ROOT / 'ci_checks' / f'check-{check}.py'),
                                     str(self.task)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(result.stdout.startswith('WARN '), result.stdout)


if __name__ == '__main__':
    unittest.main()
