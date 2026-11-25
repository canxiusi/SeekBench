#!/usr/bin/env python3
"""Check optional README managed configuration against task.toml.

Missing/manual README remains supported; manual text gets WARN, not a claim of
consistency. Stale/malformed managed sections FAIL. Repair with the stdout-only
by default tools/task-readme/generate.py and review its output before adoption.
Basis: task-readme-template.md optional README contract; TBS README consistency
concept, independently implemented. Docs: TASK_REVIEW_AUTOMATION.md#check-task-readme.
"""
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent / 'lib'))
from exempt import Exemptions, task_dirs
from task_readme import check


def main() -> int:
    exemptions = Exemptions('check-task-readme')
    failed = False
    for task in task_dirs(sys.argv[1:]):
        try:
            finding = check(Path(task))
        except (OSError, ValueError, TypeError) as error:
            finding = 'FAIL', str(error)
        if finding:
            severity, message = finding
            reason = exemptions.reason(task, 'README.md')
            if severity == 'FAIL' and reason:
                severity, message = 'WARN', f'[exempt] {reason} | {message}'
            failed |= severity == 'FAIL'
            print(f'{severity} {task}: {message}')
    return int(failed)


if __name__ == '__main__':
    raise SystemExit(main())
