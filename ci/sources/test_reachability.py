"""Positive and negative controls using real curl against a local HTTP server."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import check_reachability as check


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == '/timeout':
            time.sleep(0.3)
        code = {'/forbidden': 403, '/missing': 404, '/redirect': 302}.get(self.path, 200)
        body = b'source content'
        if self.path == '/challenge':
            body = b'<html><title>Just a moment...</title></html>'
        if self.path == '/empty':
            body = b''
        if self.path == '/large':
            body = b'x' * 2048
        if self.path == '/ua':
            body = self.headers.get('User-Agent', '').encode()
            if not body.startswith(b'curl/'):
                code = 403
        self.send_response(code)
        if self.path == '/redirect':
            self.send_header('Location', '/ok')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass


class ReachabilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f'http://127.0.0.1:{cls.server.server_port}'

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def test_http_controls(self):
        for path, expected in [('ok', 'reachable'), ('ua', 'reachable'),
                               ('redirect', 'reachable'), ('forbidden', 'forbidden'),
                               ('missing', 'http_error'), ('challenge', 'challenge'),
                               ('empty', 'empty_response')]:
            with self.subTest(path=path):
                self.assertEqual(check.probe(f'{self.base}/{path}', 2)['status'], expected)

    def test_timeout(self):
        self.assertEqual(check.probe(self.base + '/timeout', 0.05)['status'], 'timeout')

    def test_large_body_not_claimed_reachable(self):
        with patch.object(check, 'BODY_LIMIT', 1024):
            self.assertEqual(check.probe(self.base + '/large', 2)['status'], 'size_limit')

    def test_transport_error(self):
        with patch.object(check.subprocess, 'run', return_value=check.subprocess.CompletedProcess([], 6, b'000', b'')):
            self.assertEqual(check.probe('https://example.org', 2)['status'], 'transport_error')

    def test_invalid_urls_do_not_fetch(self):
        with patch.object(check.subprocess, 'run') as run:
            for url in ['file:///etc/passwd', 'https://example.org/（notes',
                        'https://example.org/a b', 'https://[bad', 'https://u:p@example.org']:
                self.assertEqual(check.probe(url, 2)['status'], 'invalid_url')
            run.assert_not_called()

    def test_inventory_formats_duplicates_and_missing_metadata(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / 'valid').mkdir()
            (root / 'missing').mkdir()
            (root / 'valid' / 'metadata.json').write_text(json.dumps({'sources': [
                {'url': self.base, 'urls': [self.base, self.base + '/ok']},
                {'note': 'context only'}, {'urls': 'not a list'}, {'url': None},
            ]}))
            rows = {row['task']: row for row in check.inventory(root)}
            self.assertEqual(rows['valid']['urls'], [self.base, self.base + '/ok'])
            self.assertEqual(len(rows['valid']['metadata_errors']), 2)
            self.assertTrue(rows['missing']['metadata_errors'])

    def test_cli_advisory_report(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            task = root / 'tasks' / 'example'
            task.mkdir(parents=True)
            (task / 'metadata.json').write_text(json.dumps({'sources': [
                {'urls': [self.base + '/ok', self.base + '/forbidden']},
            ]}))
            output = root / 'report'
            with patch('sys.argv', ['check', '--tasks-dir', str(task.parent), '--output', str(output)]):
                self.assertEqual(check.main(), 0)
            report = json.loads((output / 'report.json').read_text())
            self.assertEqual(report['tasks'][0]['reachable'], 1)
            self.assertEqual(report['tasks'][0]['status'], 'WARN')
            self.assertIn('1 / 2', (output / 'summary.md').read_text())
            with patch('sys.argv', ['check', '--tasks-dir', str(task.parent), '--output', str(output), '--inventory-only']), patch.object(check, 'probe') as probe:
                self.assertEqual(check.main(), 0)
                probe.assert_not_called()
            self.assertEqual(json.loads((output / 'report.json').read_text())['tasks'][0]['status'], 'NOT_MEASURED')


if __name__ == '__main__':
    unittest.main()
