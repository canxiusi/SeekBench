#!/usr/bin/env python3
"""WARN about relative file references in instruction.md; not a semantic proof.

Explicit working-directory prose, commands, and examples may make these valid.
Unlike TBS, do not fail tasks or assume that every runtime uses /app.
"""
from pathlib import Path
import re
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent / 'lib'))
from exempt import task_dirs

# Consume complete tokens so a basename inside /app/x.py or a URL cannot leak
# out as an independent relative-path match. Dynamic/template paths are skipped.
TOKEN = re.compile(r"[^\s`\"'<>()[\]{},;=]+")
EXTENSION = re.compile(r'\.(?:py|sh|js|ts|jsonl?|csv|toml|ya?ml|txt|md|rst|xml|html|sql|db|sqlite|npy|npz|pkl|pt|bin|dat|cfg|conf|ini|log|out|c|h|cpp|rs|go|java|zip|gz|pdf)$', re.I)


def references(text):
    for match in TOKEN.finditer(text):
        value = match.group().rstrip('.:!?')
        if (not value or '://' in value or value.startswith(('www.', '#'))
                or any(c in value for c in '$*?\\')
                or not EXTENSION.search(value)
                or Path(value).name.startswith('.') and Path(value).name.count('.') == 1):
            continue
        if re.fullmatch(r'[\w./+-]+', value):
            yield value, text.count('\n', 0, match.start()) + 1


def main(argv):
    for directory in task_dirs(argv):
        path = Path(directory) / 'instruction.md'
        if not path.is_file():
            continue  # Required-file presence is checked separately.
        hits = sorted({(value, line) for value, line in references(path.read_text())
                       if not value.startswith('/')})
        if hits:
            detail = ', '.join(f'{value} (line {line})' for value, line in hits[:8])
            print(f'WARN {directory}: instruction has {len(hits)} relative file reference(s): {detail}; '
                  'review working-directory context or use absolute paths (heuristic)')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
