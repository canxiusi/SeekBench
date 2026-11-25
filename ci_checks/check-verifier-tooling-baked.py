#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Reject explicit online pytest tooling installs in separate-verifier test.sh.

Aligns with TBS check-verifier-tooling-baked at 48c413db; independently
implemented. SDK dependencies, requirements manifests and normal tool execution
are outside this rule. --offline/--no-index local wheelhouse installs are allowed;
--find-links alone does not disable the package index. This is a literal shell
command check, not an evaluator: generated commands, sourced scripts and dynamic
package names require review. No script or package manager is executed.
"""
from __future__ import annotations

import re
import shlex
import sys
from pathlib import Path
import tomllib

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent / 'lib'))
from exempt import Exemptions, task_dirs

TOOLING = {'pytest', 'pytest-json-ctrf'}
VALUE_FLAGS = {'-r', '--requirement', '-c', '--constraint', '-i', '--index-url',
               '--extra-index-url', '-f', '--find-links', '-t', '--target', '-d',
               '--download', '--cache-dir', '--prefix', '--root', '--src', '--log',
               '--python', '-p', '--platform', '--python-version', '--implementation',
               '--abi', '--only-binary', '--no-binary', '--progress-bar', '--trusted-host',
               '--directory', '--project', '--with-requirements', '--with-editable'}


def package(token: str) -> str:
    return re.sub(r'[-_.]+', '-', re.split(r'[<>=!~\[@]', token, maxsplit=1)[0]).lower()


def commands(text: str):
    """Tokenize literal commands, discarding comments and heredoc input bodies."""
    pending, buffer, start = [], '', 1
    for number, line in enumerate(text.splitlines(), 1):
        if pending:
            delimiter, tabs = pending[0]
            if (line.lstrip('\t') if tabs else line) == delimiter:
                pending.pop(0)
            continue
        if not buffer:
            if line.lstrip().startswith('#'):
                continue
            start = number
        if line.endswith('\\'):
            buffer += line[:-1] + ' '
            continue
        buffer += line
        lexer = shlex.shlex(buffer, posix=True, punctuation_chars=';&|()<>')
        lexer.whitespace_split = True
        try:
            tokens = list(lexer)
        except ValueError:
            buffer += '\n'  # quoted strings may span lines
            continue
        buffer = ''
        for index, token in enumerate(tokens[:-1]):
            if token == '<<':
                delimiter = tokens[index + 1]
                tabs = delimiter.startswith('-')
                pending.append((delimiter[1:] if tabs else delimiter, tabs))
        segment = []
        for token in tokens + [';']:
            if token and all(char in ';&|()' for char in token):
                if segment:
                    yield start, segment
                segment = []
            else:
                segment.append(token)


def installed_tooling(tokens: list[str]) -> set[str]:
    while tokens and (tokens[0] in {'if', 'then', 'elif', 'else', 'do', '!', '{',
                                   'command', 'exec', 'env', 'sudo'} or
                      re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*=.*', tokens[0])):
        tokens = tokens[1:]
    if not tokens:
        return set()
    executable = Path(tokens[0]).name
    args = tokens[1:]
    kind = ''
    if re.fullmatch(r'python(?:\d+(?:\.\d+)?)?', executable):
        if args[:2] != ['-m', 'pip']:
            return set()
        executable, args = 'pip', args[2:]
    if executable in {'pip', 'pip3'}:
        # pip global options can precede install (e.g. --disable-pip-version-check).
        first = next((i for i, arg in enumerate(args) if not arg.startswith('-')), None)
        if first is None or args[first] != 'install':
            return set()
        args, kind = args[first + 1:], 'install'
    elif executable in {'uv', 'uvx'}:
        if executable == 'uvx':
            kind = 'run'
        else:
            sub = next((i for i, arg in enumerate(args) if arg in {'pip', 'tool', 'run'}), None)
            if sub is None:
                return set()
            prefix, command = args[:sub], args[sub:]
            if command[:2] in (['pip', 'install'], ['tool', 'install']):
                args, kind = prefix + command[2:], 'install'
            elif command[0] == 'run':
                args, kind = prefix + command[1:], 'run'
            else:
                return set()
    else:
        return set()
    hits, consumed, offline, remote = set(), None, False, False
    for arg in args:
        remote = remote or bool(re.search(r'https?://', arg))
        if consumed:
            if consumed in {'--with', '-w', '--from'} and package(arg) in TOOLING:
                hits.add(package(arg))
            consumed = None
            continue
        if arg in {'--offline', '--no-index'}:
            offline = True
        elif arg in VALUE_FLAGS | {'--with', '-w', '--from'}:
            consumed = arg
        elif arg.startswith(('--with=', '--from=')):
            value = arg.split('=', 1)[1]
            if package(value) in TOOLING:
                hits.add(package(value))
        elif arg.startswith('-'):
            continue
        elif arg in {'>', '>>', '<', '<<'}:
            break
        else:
            if package(arg) in TOOLING and (kind == 'install' or executable == 'uvx'):
                hits.add(package(arg))
            if kind == 'run':
                break  # remaining tokens belong to the invoked program
    return set() if offline and not remote else hits


def findings(text: str) -> list[tuple[int, str]]:
    return [(line, name) for line, tokens in commands(text)
            for name in sorted(installed_tooling(tokens))]


def check(task: Path) -> list[str]:
    try:
        config = tomllib.loads((task / 'task.toml').read_text())
        if config.get('verifier', {}).get('environment_mode') != 'separate':
            return []
        text = (task / 'tests/test.sh').read_text()
    except (OSError, ValueError) as exc:
        return [f'cannot inspect verifier tooling: {exc}']
    return [f'tests/test.sh:{line} installs {name} at trial time; bake it into tests/Dockerfile'
            for line, name in findings(text)]


def main(argv: list[str]) -> int:
    failed = False
    exemptions = Exemptions('check-verifier-tooling-baked')
    for display in task_dirs(argv):
        for message in check(Path(display)):
            reason = exemptions.reason(display, 'tests/test.sh')
            if reason:
                print(f'WARN {display}: [exempt] {reason} | {message}')
            else:
                print(f'FAIL {display}: {message}')
                failed = True
    return int(failed)


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
