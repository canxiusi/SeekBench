"""Exercise real local MCP HTTP transport; upstream search is simulated."""
from contextlib import contextmanager
import importlib.util
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
import urllib.request

RUNNER = Path(__file__).resolve().parents[2] / 'rl-validation/code/runner'
sys.path.insert(0, str(RUNNER))
import ark_search
import mcp_proxy


def response(url='https://example.org/paper'):
    return {'status': 'completed', 'output': [{'type': 'message', 'content': [
        {'text': 'Invented https://example.org/not-a-citation', 'annotations': [
            {'type': 'url_citation', 'url': url, 'title': 'Paper', 'summary': 'Snippet'}]}]}]}


class SearchProxyTests(unittest.TestCase):
    @contextmanager
    def server(self):
        proxy = mcp_proxy.TavilyMCPProxy('127.0.0.1', 0, 'secret-test-key', backend='ark', model='test/model')
        proxy.start()
        try:
            yield proxy
        finally:
            proxy.stop()

    def rpc(self, proxy, method, params=None):
        payload = {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params or {}}
        req = urllib.request.Request(proxy.url, data=json.dumps(payload).encode(), headers={'Content-Type': 'application/json'})
        with urllib.request.urlopen(req, timeout=5) as res:
            return json.load(res)

    def test_real_http_lists_search_and_rejects_fetch_without_upstream(self):
        with self.server() as proxy, patch.object(ark_search, '_request') as request, patch.object(mcp_proxy, '_call_tavily') as legacy:
            tools = self.rpc(proxy, 'tools/list')['result']['tools']
            self.assertEqual([tool['name'] for tool in tools], ['search'])
            for name in ('fetch', 'extract', 'crawl'):
                result = self.rpc(proxy, 'tools/call', {'name': name, 'arguments': {'url': 'https://example.org'}})
                self.assertEqual(result['error']['code'], -32602)
            request.assert_not_called()
            legacy.assert_not_called()

    def test_real_http_search_merges_citations_and_does_not_fetch(self):
        with self.server() as proxy, patch.object(ark_search, '_request', return_value=(200, response())) as request, patch.object(mcp_proxy, '_call_tavily') as legacy:
            result = self.rpc(proxy, 'tools/call', {'name': 'search', 'arguments': {'query': 'paper'}})['result']
            self.assertFalse(result['isError'])
            data = json.loads(result['content'][0]['text'])
            self.assertEqual([row['url'] for row in data['results']], ['https://example.org/paper'])
            self.assertEqual(request.call_count, 2)
            self.assertEqual(data['protocol'], 'ark-search-only-v1')
            self.assertNotIn('secret-test-key', json.dumps(result))
            legacy.assert_not_called()

    def test_failed_search_never_falls_back(self):
        with self.server() as proxy, patch.object(ark_search, '_request', return_value=(403, {})), patch.object(mcp_proxy, '_call_tavily') as legacy:
            result = self.rpc(proxy, 'tools/call', {'name': 'search', 'arguments': {'query': 'paper'}})['result']
            self.assertTrue(result['isError'])
            legacy.assert_not_called()

    def test_partial_search_is_explicit(self):
        with patch.object(ark_search, '_request', side_effect=[(200, response()), (429, {})]):
            status, data = ark_search.search('secret', 'model', {'query': 'paper'})
        self.assertEqual(status, 200)
        self.assertTrue(data['partial'])
        self.assertEqual(data['leg_statuses'], [200, 429])

    def test_invalid_arguments_make_no_requests(self):
        with patch.object(ark_search, '_request') as request:
            for args in ({}, {'query': ''}, {'query': 'a', 'count': True}, {'query': 'a', 'count': 51}, {'query': 'a', 'url': 'https://example.org'}, []):
                self.assertEqual(ark_search.search('key', 'model', args)[0], 400)
            request.assert_not_called()

    def test_only_structured_http_citations_are_used(self):
        self.assertEqual(ark_search.citations({'output': 'invalid'}), [])
        for url in ('file:///secret', 'https://user:pass@example.org', 'https://[invalid'):
            self.assertEqual(ark_search.citations(response(url)), [])

    def test_unknown_backend_and_missing_model_fail_before_binding(self):
        for backend, model in [('unknown', 'model'), ('ark', None)]:
            with self.assertRaises(ValueError):
                mcp_proxy.TavilyMCPProxy('127.0.0.1', 0, 'key', backend=backend, model=model)

    def test_request_payload_and_redirect_refusal(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        requests = []
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_POST(self):
                requests.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
                self.send_response(302)
                self.send_header('Location', 'http://127.0.0.1:1/must-not-request')
                self.end_headers()
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.object(ark_search, 'ENDPOINT', f'http://127.0.0.1:{server.server_port}'):
                status, data = ark_search._request('secret', 'model', ark_search.VERBATIM, 'paper')
            self.assertEqual(status, 302)
            self.assertEqual(data, {})
            self.assertEqual(requests[0]['tools'], [{'type': 'web_search', 'max_keyword': 1, 'limit': 10}])
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


if __name__ == '__main__':
    unittest.main()
