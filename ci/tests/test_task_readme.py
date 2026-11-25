"""Exercise README drift detection and source-preserving generator CLI."""
import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('task_readme', ROOT / 'ci_checks/lib/task_readme.py')
readme = importlib.util.module_from_spec(spec)
spec.loader.exec_module(readme)


class TaskReadmeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.task = self.root / 'task'
        self.task.mkdir()
        (self.task / 'task.toml').write_text('[task]\nname="example"\n[agent]\ntimeout_sec=120\n')

    def cli(self, *args):
        return subprocess.run([sys.executable, '-B', str(ROOT / 'tools/task-readme/generate.py'),
                               str(self.task), *map(str, args)], capture_output=True, text=True)

    def test_optional_and_handwritten(self):
        self.assertIsNone(readme.check(self.task))
        (self.task / 'README.md').write_text('Author narrative.\n')
        self.assertEqual(readme.check(self.task)[0], 'WARN')
        self.assertEqual(self.cli('--check').returncode, 0)

    def test_stale_config_detected_and_author_text_preserved(self):
        authored = '## Verification\nImportant authored details.\n'
        (self.task / 'README.md').write_text(authored)
        generated = readme.render(self.task)
        self.assertTrue(generated.endswith(authored))
        (self.task / 'README.md').write_text(generated)
        self.assertIsNone(readme.check(self.task))
        (self.task / 'task.toml').write_text('[task]\nname="example"\n[agent]\ntimeout_sec=240\n')
        self.assertEqual(self.cli('--check').returncode, 1)
        updated = readme.render(self.task)
        self.assertEqual(readme.split_managed(generated)[::2], readme.split_managed(updated)[::2])
        self.assertIn('240', updated)

    def test_malformed_markers_fail(self):
        for text in [readme.START, readme.END, readme.END+'\n'+readme.START,
                     readme.START+'\n'+readme.END+'\n'+readme.END,
                     readme.START+' inline\n'+readme.END]:
            with self.subTest(text=text):
                (self.task / 'README.md').write_text(text)
                self.assertEqual(self.cli('--check').returncode, 1)

    def test_default_stdout_never_writes_source(self):
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(readme.START, result.stdout)
        self.assertFalse((self.task / 'README.md').exists())

    def test_isolated_output_and_no_overwrite(self):
        output = self.root / 'review.md'
        self.assertEqual(self.cli('--output', output).returncode, 0)
        original = output.read_bytes()
        self.assertEqual(self.cli('--output', output).returncode, 1)
        self.assertEqual(output.read_bytes(), original)
        self.assertEqual(self.cli('--output', self.task/'README.md').returncode, 1)
        self.assertFalse((self.task/'README.md').exists())
        (self.root / 'link').symlink_to(self.task, target_is_directory=True)
        self.assertEqual(self.cli('--output', self.root/'link/README.md').returncode, 1)

    def test_markdown_values_escaped(self):
        (self.task / 'task.toml').write_text('[task]\nname="a|<script>"\n')
        text = readme.render(self.task)
        self.assertIn('a&#124;&lt;script&gt;', text)
        self.assertNotIn('<script>', text)


if __name__ == '__main__':
    unittest.main()
