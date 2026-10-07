"""Measure trial completeness independently of optional model analysis."""
import json
from pathlib import Path

from cilib import trial_info


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key')
        result[key] = value
    return result


def collect_trials(root: Path, runs: Path, tasks: list[str], mode: str,
                   agent: str, attempts: int) -> dict:
    errors = []
    try:
        records = [json.loads(line, object_pairs_hook=unique_object) for line in runs.read_text().splitlines() if line.strip()]
    except (OSError, ValueError):
        records = []
        errors.append('missing or invalid run ledger')
    if not tasks or len(set(tasks)) != len(tasks) or type(attempts) is not int or attempts < 1:
        errors.append('invalid trial plan')
    if any(not isinstance(r, dict) or r.get('task') not in tasks for r in records):
        errors.append('unexpected run record')
    measured = {}
    for task in tasks:
        job = f'{mode}-{agent}-{task}'
        matching = [r for r in records if isinstance(r, dict) and r.get('task') == task]
        if (len(matching) != 1 or matching[0].get('job') != job or
                matching[0].get('agent') != agent or
                type(matching[0].get('harbor_rc')) is not int or matching[0]['harbor_rc'] != 0):
            errors.append(f'{task}: missing, duplicate or failed Harbor run')
        directory = root / job
        trials = sorted(p for p in directory.iterdir() if p.is_dir()) if directory.is_dir() else []
        if directory.is_symlink() or any(p.is_symlink() for p in trials):
            errors.append(f'{task}: linked job or trial directory')
        trials = [p for p in trials if not p.is_symlink()]
        # Harbor puts trial directories directly under the job, alongside job files.
        rows = [trial_info(p) for p in trials]
        if len(rows) != attempts:
            errors.append(f'{task}: expected {attempts} trials, found {len(rows)}')
        rewards = []
        for row in rows:
            valid = not (row.get('infra') or row.get('integrity_errors') or row.get('exception'))
            if not valid:
                errors.append(f"{task}/{row['trial']}: invalid or unscored trial")
            rewards.append({'trial': row['trial'], 'functional': row.get('functional') if valid else None,
                            'search': (row.get('reward_json') or {}).get('search'),
                            'integrity_errors': row.get('integrity_errors', [])})
        measured[task] = rewards
    return {'status': 'INCOMPLETE' if errors else 'COMPLETE', 'errors': errors, 'tasks': measured}
