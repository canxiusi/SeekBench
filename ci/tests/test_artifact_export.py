import importlib.util
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location('artifact_export', Path(__file__).resolve().parents[1] / 'artifacts/export.py')
exporter = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(exporter)


class ArtifactExportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / 'source'
        self.source.mkdir()
        self.output = self.root / 'export'

    def archive(self, name, content, member='trial/log.txt', kind=None):
        with tarfile.open(self.source / name, 'w:gz') as tar:
            info = tarfile.TarInfo(member)
            if kind:
                info.type, info.linkname = kind, 'outside'
                tar.addfile(info)
            else:
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))

    def test_redacts_copies_and_never_modifies_originals(self):
        secret = 'synthetic-' + 'value' * 8
        raw = json.dumps({'message': secret, 'credentials': {'key': 'nested'}, 'max_tokens': 123})
        (self.source / 'summary.json').write_text(raw)
        report = exporter.export(self.source, self.output, ['*.json'], {'REVIEW_KEY': secret})
        self.assertEqual(report['status'], 'PASS')
        self.assertEqual(report['redacted'], 1)
        self.assertEqual((self.source / 'summary.json').read_text(), raw)
        public = json.loads((self.output / 'summary.json').read_text())
        self.assertNotIn(secret, json.dumps(public))
        self.assertEqual(public['credentials'], '[REDACTED]')
        self.assertEqual(public['max_tokens'], 123)

    def test_patterns_find_unknown_keys_without_printing_values(self):
        key = 'sk-' + 'a' * 40
        (self.source / 'log.txt').write_text('model output ' + key)
        report = exporter.export(self.source, self.output, ['*.txt'], {})
        self.assertEqual(report['redacted'], 1)
        self.assertNotIn(key, (self.output / 'log.txt').read_text())
        self.assertNotIn(key, json.dumps(report))

    def test_clean_sealed_archive_remains_byte_identical(self):
        self.archive('job.tar.gz', b'{"API_KEY":"${API_KEY}","functional":0.5}', 'trial/config.json')
        original = (self.source / 'job.tar.gz').read_bytes()
        report = exporter.export(self.source, self.output, ['*.tar.gz'], {})
        self.assertEqual(report['status'], 'PASS')
        self.assertEqual((self.output / 'job.tar.gz').read_bytes(), original)

    def test_secret_inside_sealed_archive_is_withheld_not_resealed(self):
        secret = 'test-' + 'secret' * 5
        self.archive('job.tar.gz', secret.encode())
        original = (self.source / 'job.tar.gz').read_bytes()
        report = exporter.export(self.source, self.output, ['*.tar.gz'], {'AGENT_KEY': secret})
        self.assertEqual(report['status'], 'WITHHELD')
        self.assertFalse((self.output / 'job.tar.gz').exists())
        self.assertEqual((self.source / 'job.tar.gz').read_bytes(), original)

    def test_archive_links_and_path_traversal_refused(self):
        self.archive('link.tar.gz', b'', kind=tarfile.SYMTYPE)
        self.archive('escape.tar.gz', b'bad', '../outside')
        report = exporter.export(self.source, self.output, ['*.tar.gz'], {})
        self.assertEqual(report['withheld'], 2)
        self.assertFalse((self.root / 'outside').exists())

    def test_symlinks_unreadable_json_and_invalid_archives_withheld(self):
        outside = self.root / 'private'
        outside.write_text('private file')
        (self.source / 'linked').symlink_to(outside)
        (self.source / 'bad.json').write_text('{')
        (self.source / 'bad.gz').write_bytes(b'not compressed')
        result = exporter.export(self.source, self.output, ['*'], {})
        self.assertEqual(result['withheld'], 3)
        self.assertEqual(sorted(p.name for p in self.output.iterdir()), ['export-report.json'])

    def test_limits_fail_closed(self):
        (self.source / 'big.txt').write_bytes(b'x' * 100)
        with patch.object(exporter, 'MAX_MEMBER', 10):
            self.assertEqual(exporter.export(self.source, self.output, ['*'], {})['status'], 'WITHHELD')

    def test_empty_and_overlapping_exports_do_not_pass(self):
        self.assertEqual(exporter.export(self.source, self.output, ['*.json'], {})['status'], 'WITHHELD')
        with self.assertRaises(ValueError):
            exporter.export(self.source, self.source / 'copy', ['*'], {})
        with self.assertRaises(ValueError):
            exporter.export(self.source, self.root / 'other', ['../*'], {})


if __name__ == '__main__':
    unittest.main()
