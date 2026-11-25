#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""SeekBench ci_checks shared helper: exemptions and the default task list.

One implementation of the exemption rule for every check
(Docs: TASK_REVIEW_AUTOMATION.md#exemptions).

An entry of ci_checks/exceptions/<check-name>.txt is honoured for a task directory only when
  - the directory sits directly under a directory named `tasks` (fixtures under
    ci_checks/test-tasks/, or a copy anywhere else with the same name, are never exempted), and
  - its name is listed in ci_checks/exceptions/BASELINE_TASKS.txt (the tasks released before CI
    existed; new tasks cannot be exempted, see check-exceptions-baseline), and
  - the entry has a reason.

Exceptions file format, one entry per line (blank lines and `#` lines ignored):
    <task-id>  # reason                    whole task
    <task-id>:<relative/path>  # reason    only findings in that file (checks that report a file)
An entry without a reason, or for a task outside the baseline, is ignored with a note on stderr.

Python checks:
    sys.path.insert(0, str(<ci_checks>/"lib")); from exempt import Exemptions, task_dirs
    EXC = Exemptions("check-x"); EXC.reason(task_dir[, relpath]) -> reason or None
    task_dirs(argv) -> argv, or every tasks/*/ of the repository (as `tasks/<id>`) when empty

Command line:
    <check core> | exempt.py <check-name>
        filter: copies stdin to stdout, rewriting `FAIL <task_dir>: <reason>` to
        `WARN <task_dir>: [exempt] <exemption reason> | <reason>` for exempted tasks (whole-task
        entries only). Exit 1 if any FAIL line remains, else 0.
    exempt.py --reason <check-name> <task_dir> [<relative/path>]
        prints the exemption reason and exits 0 if exempted, exits 1 otherwise (for shell checks).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

CI_CHECKS_DIR = Path(__file__).resolve().parent.parent
OSS_ROOT = CI_CHECKS_DIR.parent
EXCEPTIONS_DIR = CI_CHECKS_DIR / "exceptions"
BASELINE_NAME = "BASELINE_TASKS.txt"


def _note(msg: str) -> None:
    print(f"exempt.py: {msg}", file=sys.stderr)


def read_baseline(exceptions_dir: Path = EXCEPTIONS_DIR) -> list[tuple[int, str]]:
    """[(line number, task id)] of BASELINE_TASKS.txt; missing file -> []."""
    p = Path(exceptions_dir) / BASELINE_NAME
    out: list[tuple[int, str]] = []
    if not p.is_file():
        return out
    for n, raw in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
        s = raw.split("#", 1)[0].strip()
        if s:
            out.append((n, s))
    return out


def read_entries(path: Path) -> list[tuple[int, str, str]]:
    """[(line number, key, reason)] of an exceptions file; reason is "" when missing."""
    out: list[tuple[int, str, str]] = []
    p = Path(path)
    if not p.is_file():
        return out
    for n, raw in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        key, sep, reason = s.partition("#")
        out.append((n, key.strip(), reason.strip() if sep else ""))
    return out


def entry_task_id(key: str) -> str:
    return key.split(":", 1)[0]


def exemptible_id(task_dir: str, baseline: set[str]) -> str | None:
    """Task id of task_dir if it may be exempted at all (direct child of `tasks/`, in baseline)."""
    norm = os.path.normpath(os.path.abspath(str(task_dir)))
    tid = os.path.basename(norm)
    parent = os.path.basename(os.path.dirname(norm))
    if parent == "tasks" and tid in baseline:
        return tid
    return None


class Exemptions:
    def __init__(self, check: str, exceptions_dir: Path = EXCEPTIONS_DIR, quiet: bool = False):
        self.check = check
        exceptions_dir = Path(exceptions_dir)
        self.baseline = {tid for _, tid in read_baseline(exceptions_dir)}
        self.entries: dict[str, str] = {}
        path = exceptions_dir / f"{check}.txt"
        for n, key, reason in read_entries(path):
            where = f"{path.name}:{n}"
            if not key or not reason:
                if not quiet:
                    _note(f"{where}: entry '{key}' has no reason; ignored")
                continue
            if entry_task_id(key) not in self.baseline:
                if not quiet:
                    _note(f"{where}: '{entry_task_id(key)}' is not in {BASELINE_NAME}; ignored")
                continue
            self.entries[key] = reason

    def reason(self, task_dir: str, rel: str | None = None) -> str | None:
        """Exemption reason for a finding in task_dir (optionally in file rel), else None."""
        tid = exemptible_id(task_dir, self.baseline)
        if tid is None:
            return None
        if rel:
            r = self.entries.get(f"{tid}:{rel}")
            if r:
                return r
        return self.entries.get(tid)


def task_dirs(argv: list[str]) -> list[str]:
    """argv if non-empty; otherwise every tasks/*/ of the repository, as `tasks/<id>`, after
    changing into the repository root (same default as lib/common.sh)."""
    if argv:
        return list(argv)
    os.chdir(OSS_ROOT)
    tasks = Path("tasks")
    if not tasks.is_dir():
        return []
    return sorted(f"tasks/{p.name}" for p in tasks.iterdir() if p.is_dir())


def _filter(check: str) -> int:
    exc = Exemptions(check)
    failed = False
    for raw in sys.stdin:
        line = raw.rstrip("\n")
        if line.startswith("FAIL "):
            path, sep, reason = line[5:].partition(": ")
            r = exc.reason(path) if sep else None
            if r:
                print(f"WARN {path}: [exempt] {r} | {reason}")
                continue
            failed = True
        print(line)
    sys.stdout.flush()
    return 1 if failed else 0


def main(argv: list[str]) -> int:
    if len(argv) in (3, 4) and argv[0] == "--reason":
        r = Exemptions(argv[1]).reason(argv[2], argv[3] if len(argv) == 4 else None)
        if r:
            print(r)
            return 0
        return 1
    if len(argv) != 1 or argv[0].startswith("-"):
        print("usage: exempt.py <check-name>  |  exempt.py --reason <check-name> <task_dir> [<rel>]",
              file=sys.stderr)
        return 2
    return _filter(argv[0])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
