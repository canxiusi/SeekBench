"""Parse Harbor aggregate rubric reports without counting per-trial copies twice."""
from __future__ import annotations

import json
from pathlib import Path
import tomllib

OUTCOMES = ('PASS', 'FAIL', 'NOT_APPLICABLE')


def criteria_names(rubric: Path) -> set[str]:
    with rubric.open('rb') as stream:
        criteria = tomllib.load(stream)['criteria']
    names = [entry['name'] for entry in criteria]
    if not names or any(not isinstance(name, str) or not name for name in names) or len(set(names)) != len(names):
        raise ValueError('rubric must contain uniquely named criteria')
    return set(names)


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key')
        result[key] = value
    return result


def collect(root: Path, filename: str, criteria: set[str], expected_records: int) -> dict:
    """Read results[].checks from check_report.json / aggregate analysis.json.

    Missing/errored records remain visible and cannot masquerade as zero failed criteria.
    Individual verdict FAILs remain advisory; incomplete measurements are errors.
    """
    counts = {name: {outcome: 0 for outcome in OUTCOMES} for name in sorted(criteria)}
    errors = []
    records = complete = 0
    reports = 0
    for path in sorted(root.rglob(filename)) if root.is_dir() else []:
        label = path.relative_to(root).as_posix()
        try:
            data = json.loads(path.read_text(), object_pairs_hook=unique_object)
        except (OSError, ValueError):
            errors.append(f'{label}: unreadable JSON')
            continue
        if not isinstance(data, dict):
            errors.append(f'{label}: report must be an object')
            continue
        if 'results' not in data:
            # Per-trial analysis files have checks directly; the aggregate is authoritative.
            if filename == 'analysis.json' and isinstance(data.get('checks'), dict):
                continue
            errors.append(f'{label}: missing results array')
            continue
        entries = data['results']
        if not isinstance(entries, list):
            errors.append(f'{label}: results must be an array')
            continue
        reports += 1
        for index, entry in enumerate(entries):
            records += 1
            where = f'{label}: results[{index}]'
            if not isinstance(entry, dict) or entry.get('error'):
                errors.append(f'{where}: judge failed')
                continue
            checks = entry.get('checks')
            if not isinstance(checks, dict):
                errors.append(f'{where}: missing checks object')
                continue
            valid = True
            if set(checks) != criteria:
                missing, extra = sorted(criteria - set(checks)), sorted(set(checks) - criteria)
                errors.append(f'{where}: missing criteria={missing}; unexpected criteria={extra}')
                valid = False
            for name in sorted(criteria & set(checks)):
                verdict = checks[name]
                outcome = verdict.get('outcome') if isinstance(verdict, dict) else None
                if not isinstance(outcome, str) or outcome.upper() not in OUTCOMES:
                    errors.append(f'{where}: invalid outcome for {name}')
                    valid = False
                else:
                    counts[name][outcome.upper()] += 1
            complete += valid
    if records != expected_records:
        errors.append(f'expected {expected_records} records, found {records}')
    if not reports:
        errors.append('no aggregate rubric report found')
    return dict(status='COMPLETE' if not errors else 'NOT_MEASURED_OR_INCOMPLETE',
                counts=counts, expected_records=expected_records, records=records,
                complete_records=complete, errors=errors)
