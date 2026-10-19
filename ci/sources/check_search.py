#!/usr/bin/env python3
"""Measure citation discovery through an existing Ark search adapter; never fetch sources."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit, urlunsplit

from check_reachability import inventory, invalid_url


def normalized(url: str) -> str:
    if invalid_url(url):
        return ''
    part = urlsplit(url)
    return urlunsplit((part.scheme.lower(), part.netloc.lower(), part.path or '/', part.query, ''))


def document_id(url: str) -> str | None:
    """Only recognize explicit arXiv aliases; never treat a shared host as a document."""
    if invalid_url(url):
        return None
    part = urlsplit(url)
    if part.hostname not in ('arxiv.org', 'www.arxiv.org', 'export.arxiv.org'):
        return None
    match = re.fullmatch(r'/(?:abs|pdf|html)/(\d{4}\.\d{4,5})(v\d+)?(?:\.pdf)?/?', part.path)
    return match[1] if match else None


def classify(url: str, results: list[dict]) -> str:
    if invalid_url(url):
        return 'invalid_url'
    candidates = [r.get('url', '') for r in results if isinstance(r, dict)]
    if any(isinstance(u, str) and normalized(u) == normalized(url) for u in candidates):
        return 'exact_url_citation'
    identifier = document_id(url)
    if identifier and any(isinstance(u, str) and document_id(u) == identifier for u in candidates):
        return 'same_arxiv_work_version_unverified'
    return 'other_citations' if candidates else 'no_citations'


def plan(root: Path) -> tuple[list[dict], list[dict]]:
    tasks = inventory(root)
    urls = {}
    for task in tasks:
        for url in task['urls']:
            urls.setdefault(url, {'url': url, 'tasks': [], 'query': url})['tasks'].append(task['task'])
        # Prefer registered source titles while keeping document identifiers in the query.
        try:
            sources = json.loads((root / task['task'] / 'metadata.json').read_text())['sources']
            for source in sources:
                if not isinstance(source, dict):
                    continue
                values = source.get('urls', [])
                values = values if isinstance(values, list) else []
                values = values + ([source['url']] if 'url' in source else [])
                title = source.get('title')
                for url in values:
                    if isinstance(url, str) and url in urls and isinstance(title, str) and title.strip():
                        identifier = document_id(url)
                        urls[url]['query'] = ((identifier + ' ') if identifier else '') + title.strip()
        except (OSError, ValueError, KeyError, TypeError):
            pass  # inventory already records metadata errors
    return tasks, list(urls.values())


def load_adapter(path: Path, log: Path):
    """The operator supplies a trusted, existing arkweb_mcp.py installation."""
    spec = importlib.util.spec_from_file_location('ci_ark_search_adapter', path)
    if spec is None or spec.loader is None:
        raise ValueError('cannot load search adapter')
    module = importlib.util.module_from_spec(spec)
    argv = sys.argv
    try:
        sys.argv = [str(path)]
        spec.loader.exec_module(module)
    finally:
        sys.argv = argv
    module.LOG = str(log)

    def refuse_fetch(*args, **kwargs):
        raise RuntimeError('direct source fetching is disabled')

    module._fetch = refuse_fetch
    return module


def query(adapter, text: str) -> dict:
    try:
        status, _, results = adapter._search(text, 10)
        if status != 200:
            return {'status': 'api_error', 'http_status': status, 'citations': []}
        citations = [{'url': r['url'], 'title': r.get('title', '')}
                     for r in results if isinstance(r, dict) and isinstance(r.get('url'), str)
                     and not invalid_url(r['url'])]
        return {'status': 'ok', 'http_status': status, 'citations': citations}
    except Exception as error:
        # Provider exception messages may contain credentials or request bodies.
        return {'status': 'adapter_error', 'error_type': type(error).__name__, 'citations': []}


def write(path: Path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + '\n')


def run(root: Path, output: Path, adapter_path: Path, max_queries: int, execute: bool) -> int:
    tasks, sources = plan(root)
    eligible = [r for r in sources if not invalid_url(r['url'])]
    planned_queries = 1 + len(eligible)  # includes provider positive control
    if not tasks or not sources:
        raise ValueError('empty task/source inventory')
    if output.exists():
        raise ValueError('use a fresh report directory')
    output.mkdir(parents=True)
    record = {'schema': 1, 'measurement': 'search_citation_discovery',
              'planned_queries': planned_queries, 'maximum_api_calls': 2 * planned_queries,
              'task_count': len(tasks), 'unique_urls': len(sources), 'sources': sources,
              'tasks': tasks, 'direct_fetch': False}
    write(output / 'plan.json', record)
    if not execute:
        print(json.dumps({k: v for k, v in record.items() if k not in ('sources', 'tasks')}))
        return 0
    if max_queries < planned_queries:
        raise ValueError('query cap is lower than complete plan; no API requests made')
    adapter = load_adapter(adapter_path, output / 'provider-usage.jsonl')
    control = query(adapter, 'Python documentation docs.python.org')
    control_ok = control['status'] == 'ok' and any(
        urlsplit(c['url']).hostname == 'docs.python.org' for c in control['citations'])
    report = {'schema': 1, 'measurement': record['measurement'], 'direct_fetch': False,
              'observed_at': datetime.now(timezone.utc).isoformat(),
              'adapter_sha256': hashlib.sha256(adapter_path.read_bytes()).hexdigest(),
              'model': adapter.MODEL, 'positive_control': control,
              'queries_attempted': 1, 'tasks': tasks, 'sources': [], 'complete': False,
              'limits': 'Citations do not prove full-text access, factual correctness, or required version availability.'}
    if control_ok:
        for index, source in enumerate(sources, 1):
            row = dict(source)
            if invalid_url(row['url']):
                row.update(status='invalid_url', citations=[])
            else:
                measured = query(adapter, row['query'])
                report['queries_attempted'] += 1
                row.update(measured)
                if measured['status'] == 'ok':
                    row['status'] = classify(row['url'], row['citations'])
            report['sources'].append(row)
            with (output / 'progress.jsonl').open('a') as stream:
                stream.write(json.dumps(row, ensure_ascii=False) + '\n')
            print(f"SOURCE {index}/{len(sources)} {row['status']}", flush=True)
        report['complete'] = not any(r['status'] in ('api_error', 'adapter_error') for r in report['sources'])
    report['counts'] = dict(Counter(r['status'] for r in report['sources']))
    report['metadata_errors'] = sum(len(t['metadata_errors']) for t in tasks)
    report['complete'] = report['complete'] and report['metadata_errors'] == 0
    report['api_calls_attempted_upper_bound'] = 2 * report['queries_attempted']
    write(output / 'report.json', report)
    lines = ['# Search citation discovery (advisory)', '',
             f"Complete measurement: {report['complete']}; control passed: {control_ok}.",
             f"Tasks: {len(tasks)}; registered URLs: {len(sources)}; measured: {len(report['sources'])}.",
             f"Search queries attempted: {report['queries_attempted']} (two API calls per query).", '',
             report['limits'], '', 'No direct source HTTP requests were made.', '',
             '| Observation | Count |', '| --- | --- |']
    lines.extend(f'| {key} | {value} |' for key, value in sorted(report['counts'].items()))
    (output / 'summary.md').write_text('\n'.join(lines) + '\n')
    return 0 if report['complete'] else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tasks-dir', type=Path, default=Path('tasks'))
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--adapter', type=Path)
    parser.add_argument('--max-queries', type=int, default=0)
    parser.add_argument('--execute', action='store_true', help='Authorize this bounded search plan')
    args = parser.parse_args()
    if args.execute and not args.adapter:
        parser.error('--execute requires --adapter')
    return run(args.tasks_dir, args.output, args.adapter, args.max_queries, args.execute)


if __name__ == '__main__':
    raise SystemExit(main())
