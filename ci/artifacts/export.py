#!/usr/bin/env python3
"""Export inspected copies; never modify original measurement/provenance files."""
from __future__ import annotations

import argparse
import base64
import gzip
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import tarfile
import urllib.parse
import zipfile

SECRET_NAME = re.compile(r'(?:api[_-]?key|(?:^|[_-])token$|secret|password|authorization|credential)', re.I)
SHAPES = [
    re.compile(rb'(?<![A-Za-z0-9])sk-(?:ant-|proj-)?[A-Za-z0-9_-]{16,}'),
    re.compile(rb'(?<![A-Za-z0-9])gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}'),
    re.compile(rb'(?i)(?:Bearer\s+)[A-Za-z0-9._~+/=-]{16,}'),
    re.compile(rb'(?i)(?:[A-Za-z_]*(?:API_KEY|TOKEN|SECRET|PASSWORD))=[^\s\x22\x27\\]{8,}'),
]
REDACTED = b'[REDACTED]'
MAX_MEMBER = 64 * 1024 * 1024
MAX_EXPANDED = 1024 * 1024 * 1024


def secret_values(environ: dict[str, str]) -> list[bytes]:
    found = set()
    for name, value in environ.items():
        if not value or not (SECRET_NAME.search(name) or name in ('AGENT_KEY', 'ANALYZE_KEY', 'REVIEW_KEY', 'SEARCH_SECRET_VALUE')):
            continue
        if len(value) < 8:
            continue
        found.update((value.encode(), urllib.parse.quote(value, safe='').encode(),
                      json.dumps(value)[1:-1].encode(), base64.b64encode(value.encode())))
    return sorted(found, key=len, reverse=True)


def scrub(raw: bytes, values: list[bytes]) -> bytes:
    for value in values:
        raw = raw.replace(value, REDACTED)
    for pattern in SHAPES:
        raw = pattern.sub(REDACTED, raw)
    return raw


def structural(value):
    if isinstance(value, dict):
        return {key: '[REDACTED]' if SECRET_NAME.search(key) and child not in (None, '', '[REDACTED]')
                and not (isinstance(child, str) and re.fullmatch(r'\$\{[A-Z_][A-Z0-9_]*\}|\{env:[A-Z_][A-Z0-9_]*\}', child))
                else structural(child) for key, child in value.items()}
    if isinstance(value, list):
        return [structural(child) for child in value]
    return value


def inspect_bytes(raw: bytes, name: str, values: list[bytes], *, depth=0, budget=None) -> bytes:
    """Archives remain byte-identical; any needed redaction withholds the archive."""
    if budget is None:
        budget = [MAX_EXPANDED]
    if len(raw) > MAX_MEMBER or depth > 3:
        raise ValueError('inspection size/depth limit')
    budget[0] -= len(raw)
    if budget[0] < 0:
        raise ValueError('expanded inspection limit')
    archive = (name.endswith(('.tar.gz', '.tgz', '.tar', '.zip', '.gz'))
               or raw.startswith((b'\x1f\x8b', b'PK\x03\x04')))
    if archive:
        def inspect_member(member_name, content):
            if scrub(member_name.encode(), values) != member_name.encode():
                raise ValueError('sensitive archive member name')
            if inspect_bytes(content, member_name, values, depth=depth + 1, budget=budget) != content:
                raise ValueError('sealed archive needs redaction; withhold instead')

        try:
            if name.endswith('.zip') or raw.startswith(b'PK\x03\x04'):
                with zipfile.ZipFile(io.BytesIO(raw)) as stream:
                    seen = set()
                    for member in stream.infolist():
                        safe_path(member.filename.rstrip('/'))
                        if member.filename in seen or len(seen) >= 10000:
                            raise ValueError('duplicate/too many archive members')
                        seen.add(member.filename)
                        if (member.external_attr >> 16) & 0o170000 == 0o120000:
                            raise ValueError('archive symlink')
                        if member.file_size > MAX_MEMBER:
                            raise ValueError('archive member size limit')
                        if not member.is_dir():
                            inspect_member(member.filename, stream.read(member))
            elif name.endswith('.gz') and not name.endswith(('.tar.gz', '.tgz')):
                with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
                    inspect_member(name[:-3], stream.read(MAX_MEMBER + 1))
            else:
                with tarfile.open(fileobj=io.BytesIO(raw), mode='r:*') as stream:
                    seen = set()
                    for member in stream:
                        safe_path(member.name.rstrip('/'))
                        if member.name in seen or len(seen) >= 10000 or not (member.isfile() or member.isdir()):
                            raise ValueError('duplicate or unsupported archive member')
                        seen.add(member.name)
                        if member.size > MAX_MEMBER:
                            raise ValueError('archive member size limit')
                        if member.isfile():
                            inspect_member(member.name, stream.extractfile(member).read())
        except (OSError, EOFError, tarfile.TarError, zipfile.BadZipFile) as exc:
            raise ValueError('uninspectable archive') from exc
        return raw
    cooked = scrub(raw, values)
    if name.endswith(('.json', '.jsonl')):
        try:
            if name.endswith('.jsonl'):
                before = [json.loads(line) for line in cooked.splitlines() if line.strip()]
                after = [structural(row) for row in before]
                if before != after:
                    cooked = b''.join(json.dumps(row, ensure_ascii=False, allow_nan=False).encode() + b'\n' for row in after)
            else:
                before = json.loads(cooked)
                after = structural(before)
                if before != after:
                    cooked = json.dumps(after, ensure_ascii=False, indent=2, allow_nan=False).encode() + b'\n'
        except (ValueError, UnicodeError) as exc:
            raise ValueError('uninspectable structured output') from exc
    return cooked


def safe_path(name: str) -> None:
    if (not name or '\\' in name or name.startswith('/')
            or any(part in ('', '.', '..') for part in name.split('/'))):
        raise ValueError('unsafe relative path')


def export(source: Path, output: Path, includes: list[str], environ=None) -> dict:
    source, output = source.resolve(), output.absolute()
    if output.resolve().is_relative_to(source) or source.is_relative_to(output.resolve()):
        raise ValueError('export must be separate from source')
    if output.exists() or output.is_symlink():
        raise ValueError('use a fresh export directory')
    values = secret_values(os.environ if environ is None else environ)
    selected = set()
    for pattern in includes:
        safe_path(pattern)
        selected.update(source.glob(pattern))
    files = set()
    for path in selected:
        if path.is_dir() and not path.is_symlink():
            files.update(p for p in path.rglob('*') if not p.is_dir() or p.is_symlink())
        else:
            files.add(path)
    output.mkdir(parents=True)
    report = {'scanned': 0, 'clean': 0, 'redacted': 0, 'withheld': 0}
    for path in sorted(files):
        report['scanned'] += 1
        try:
            relative = path.relative_to(source)
            safe_path(relative.as_posix())
            cursor = source
            for part in relative.parts:
                cursor /= part
                if cursor.is_symlink():
                    raise ValueError('symlink')
            if not path.is_file() or path.stat().st_size > MAX_MEMBER:
                raise ValueError('unsupported file')
            if scrub(relative.as_posix().encode(), values) != relative.as_posix().encode():
                raise ValueError('sensitive path')
            raw = path.read_bytes()
            cooked = inspect_bytes(raw, path.name, values)
            target = output / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(cooked)
            target.chmod(0o600)
            report['clean' if cooked == raw else 'redacted'] += 1
        except (ValueError, OSError, UnicodeError):
            report['withheld'] += 1
    report['status'] = 'PASS' if report['scanned'] and not report['withheld'] else 'WITHHELD'
    (output / 'export-report.json').write_text(json.dumps(report, indent=2) + '\n')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--include', action='append', required=True)
    args = parser.parse_args()
    try:
        result = export(args.source, args.output, args.include)
        print(json.dumps(result))
        return int(result['status'] != 'PASS')
    except (ValueError, OSError):
        print('Artifact export refused; no output is approved for upload.')
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
