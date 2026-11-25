# SPDX-License-Identifier: Apache-2.0
# SeekBench ci_checks shared helper: minimal Dockerfile instruction parser.
# Joins backslash continuations, drops comment lines and parser directives,
# yields (first_line_number, INSTRUCTION, argument_string).
import re

_INSTR = re.compile(r"^\s*([A-Za-z]+)\s*(.*)$", re.S)


def instructions(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        raw = f.read().split("\n")
    buf, start = [], None
    for n, line in enumerate(raw, 1):
        s = line.strip()
        if not buf and (not s or s.startswith("#")):
            continue
        if buf and s.startswith("#"):
            continue  # comment lines inside a continuation are ignored by docker
        if start is None:
            start = n
        if line.rstrip().endswith("\\"):
            buf.append(line.rstrip()[:-1])
            continue
        buf.append(line)
        text = " ".join(x.strip() for x in buf)
        buf, s0 = [], start
        start = None
        m = _INSTR.match(text)
        if m:
            yield s0, m.group(1).upper(), m.group(2).strip()
    if buf:
        text = " ".join(x.strip() for x in buf)
        m = _INSTR.match(text)
        if m:
            yield start, m.group(1).upper(), m.group(2).strip()


def copy_sources(args):
    """Return (sources, dest, flags) for a COPY/ADD argument string (shell or JSON form)."""
    import json
    import shlex
    a = args.strip()
    if a.startswith("["):
        try:
            toks = json.loads(a)
        except Exception:  # noqa: BLE001
            toks = shlex.split(a)
    else:
        try:
            toks = shlex.split(a)
        except ValueError:
            toks = a.split()
    flags = [t for t in toks if t.startswith("--")]
    rest = [t for t in toks if not t.startswith("--")]
    if len(rest) < 2:
        return [], (rest[0] if rest else ""), flags
    return rest[:-1], rest[-1], flags
