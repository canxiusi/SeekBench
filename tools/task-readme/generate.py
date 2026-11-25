#!/usr/bin/env python3
"""Render an optional README configuration block without modifying task sources.

Default: stdout. --check verifies only adopted managed blocks. --output creates
one new file outside both the input task and the repository's original tasks.
Existing output files are never overwritten. Authored text is preserved exactly.
"""
import argparse
from pathlib import Path
import sys

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'ci_checks/lib'))
from task_readme import check, render


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('task', type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--check', action='store_true')
    mode.add_argument('--output', type=Path)
    args = parser.parse_args()
    try:
        if args.check:
            finding = check(args.task)
            if finding:
                print(f'{finding[0]} {args.task}: {finding[1]}')
            return int(bool(finding and finding[0] == 'FAIL'))
        text = render(args.task)
        if args.output:
            output = args.output.resolve()
            if any(output.is_relative_to(root.resolve()) for root in (args.task, ROOT / 'tasks')):
                raise ValueError('output must be outside task sources; use an isolated review file')
            with args.output.open('x') as stream:
                stream.write(text)
        else:
            sys.stdout.write(text)
    except (OSError, ValueError, TypeError) as error:
        parser.exit(1, f'ERROR: {error}\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
