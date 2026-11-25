#!/usr/bin/env bash
# Copyright (c) Terminal-Bench-Science / harbor-framework benchmark-template authors.
# Licensed under the Apache License, Version 2.0 (the "License"); you may not use
# this file except in compliance with the License. You may obtain a copy at
#     http://www.apache.org/licenses/LICENSE-2.0
# Unless required by applicable law or agreed to in writing, software distributed
# under the License is distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR
# CONDITIONS OF ANY KIND, either express or implied.
# Source: terminal-bench-science ci_checks/check-compose-host-binds.sh (commit 48c413db).
# Modified for SeekBench: flat tasks/<id>/ layout (no task.toml discovery
# by depth); also covers tests/docker-compose*.y{a,}ml (judge-side sidecars);
# one Python process per task; contract of ci_checks/lib/common.sh. The YAML
# parser is used when PyYAML is installed, otherwise the built-in line parser
# (identical results on the fixture; CI runners may lack PyYAML).
#
# check-compose-host-binds
#   What: environment/ or tests/ docker-compose*.yml|yaml must not mount a host
#         path into a service: short syntax `- ./x:/y`, `- ../x:/y`, `- /x:/y`,
#         `- ~/x:/y`, or long syntax `type: bind`. Named volumes, `type: volume`
#         and ${VAR} sources are allowed. The top-level `volumes:` block is
#         ignored. (None of the 42 shipped tasks uses compose today.)
#   Why:  the task runs inside a sandbox / remote docker host where the host
#         path may be empty or missing, and a bind mount leaks the host layout
#         into the task; shared state between agent and sidecars must go
#         through named volumes.
#   Fix:  replace `./shared:/shared` with a named volume (`shared:/shared` plus
#         a top-level `volumes: {shared: {}}`).
#   Basis: TBS check-compose-host-binds.
# Docs: TASK_REVIEW_AUTOMATION.md#check-compose-host-binds

. "$(cd "$(dirname "$0")" && pwd)/lib/common.sh"

core() {
    local t f failed=0 files
    for t in "$@"; do
        [ -d "$t" ] || continue
        files=()
        for f in "$t"/environment/docker-compose*.yml "$t"/environment/docker-compose*.yaml \
                 "$t"/tests/docker-compose*.yml "$t"/tests/docker-compose*.yaml; do
            [ -f "$f" ] && files+=("$f")
        done
        [ ${#files[@]} -eq 0 ] && continue
        "$PY" -B - "$t" "${files[@]}" <<'PYEOF' || failed=1
import os
import re
import sys

flags = []  # human-readable reason strings


def strip_quotes(s):
    s = s.strip()
    if len(s) >= 2 and s[0] in "\"'" and s[-1] == s[0]:
        s = s[1:-1]
    return s


def flag_short(entry):
    """entry: the raw mount string after the leading '- '."""
    # Drop an inline comment (" # ...") but keep '#' embedded in a value.
    e = entry
    hidx = e.find(" #")
    if hidx != -1:
        e = e[:hidx]
    e = strip_quotes(e)
    if not e:
        return
    if e[0] == "$":
        return  # ${VAR}-style source -> allowed
    src = strip_quotes(e.split(":", 1)[0])
    if not src:
        return
    if src[0] == "$":
        return
    if src[0] in "./~":
        flags.append(
            "host bind mount '%s' — use a named volume instead" % e
        )


def flag_long(item_lines):
    """item_lines: list of 'key: value' strings forming one long-syntax mount."""
    d = {}
    for ln in item_lines:
        if ":" not in ln:
            continue
        k, v = ln.split(":", 1)
        d[k.strip()] = strip_quotes(v)
    typ = d.get("type", "").strip().strip("\"'")
    src = d.get("source", "")
    if typ == "bind":
        shown = src if src else "(bind)"
        flags.append(
            "host bind mount '%s' (type: bind) — use a named volume instead"
            % shown
        )


MAP_KEY = re.compile(r"^[A-Za-z_][\w-]*:(\s|$)")


def process_item(item_lines):
    first = item_lines[0]
    if MAP_KEY.match(first):
        flag_long(item_lines)
    else:
        flag_short(first)


def indent_of(line):
    return len(line) - len(line.lstrip(" "))


def parse_lines(text):
    lines = text.split("\n")
    n = len(lines)
    active = False   # inside a service-level `volumes:` list
    vindent = -1
    i = 0
    while i < n:
        raw = lines[i]
        stripped = raw.strip()
        if stripped == "" or stripped.startswith("#"):
            i += 1
            continue
        ind = indent_of(raw)

        if active and ind <= vindent:
            active = False

        if not active:
            key = stripped.split(":", 1)[0].strip()
            if key == "volumes":
                after = stripped.split(":", 1)[1].strip() if ":" in stripped else ""
                # Only block-form, indented (service-level) volumes lists.
                if after == "" and ind > 0:
                    active = True
                    vindent = ind
            i += 1
            continue

        # Inside a service-level volumes list.
        if stripped.startswith("- ") or stripped == "-":
            item_indent = ind
            rest = stripped[1:].strip()
            item_lines = [rest] if rest else []
            j = i + 1
            while j < n:
                r2 = lines[j]
                s2 = r2.strip()
                if s2 == "" or s2.startswith("#"):
                    j += 1
                    continue
                if indent_of(r2) <= item_indent:
                    break
                item_lines.append(s2)
                j += 1
            if item_lines:
                process_item(item_lines)
            i = j
            continue

        i += 1


def parse_yaml(text):
    import yaml
    data = yaml.safe_load(text)
    if not isinstance(data, dict):
        return
    services = data.get("services")
    if not isinstance(services, dict):
        return
    for svc in services.values():
        if not isinstance(svc, dict):
            continue
        vols = svc.get("volumes")
        if not isinstance(vols, list):
            continue
        for v in vols:
            if isinstance(v, str):
                flag_short(v)
            elif isinstance(v, dict):
                typ = str(v.get("type", "")).strip()
                if typ == "bind":
                    src = v.get("source", "")
                    shown = src if src else "(bind)"
                    flags.append(
                        "host bind mount '%s' (type: bind) — use a named "
                        "volume instead" % shown
                    )


try:
    import yaml  # noqa: F401
    have_yaml = True
except Exception:
    have_yaml = False

failed = False
task = sys.argv[1]
for path in sys.argv[2:]:
    flags.clear()
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    except Exception:
        continue
    try:
        if have_yaml:
            parse_yaml(text)
        else:
            parse_lines(text)
    except Exception:
        # On any unexpected parse error, fall back to the line parser rather
        # than producing a result from a half-parsed structure.
        flags.clear()
        try:
            parse_lines(text)
        except Exception:
            continue
    seen = set()
    unique = [r for r in flags if not (r in seen or seen.add(r))]
    rel = os.path.relpath(path, task)
    for r in unique:
        failed = True
        print(f"FAIL {task}: {rel}: {r}")

sys.exit(1 if failed else 0)
PYEOF
    done
    return $failed
}

ws_run check-compose-host-binds core "$@"
