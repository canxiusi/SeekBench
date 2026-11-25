#!/usr/bin/env bash
# Copyright (c) Terminal-Bench-Science / harbor-framework benchmark-template authors.
# Licensed under the Apache License, Version 2.0 (the "License"); you may not use
# this file except in compliance with the License. You may obtain a copy at
#     http://www.apache.org/licenses/LICENSE-2.0
# Unless required by applicable law or agreed to in writing, software distributed
# under the License is distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR
# CONDITIONS OF ANY KIND, either express or implied.
# Source: terminal-bench-science ci_checks/check-separate-verifier.sh (commit 48c413db).
# Modified for SeekBench: rewritten in Python on the shared Dockerfile
# parser; requires test.sh itself to be baked at /tests/test.sh; the TBS rule
# "tests/Dockerfile must `RUN mkdir -p` every artifact parent" is dropped: with
# the Harbor version we pin (0.24.0) 38 of the 42 shipped tasks have no such
# mkdir and still record oracle/nop readings that require /app to arrive in the
# judge container; contract of ci_checks/lib/common.sh.
#
# check-separate-verifier
#   What: (1) task.toml parses and [verifier] environment_mode = "separate";
#         (2) `artifacts` is top-level (not under [verifier], where Harbor drops it);
#         (3) tests/Dockerfile exists;
#         (4) it COPY/ADDs into /tests, and test.sh ends up at /tests/test.sh
#             (`COPY . /tests/` or `COPY test.sh /tests/...`).
#   Why:  separate mode runs the judge in a fresh container built from
#         tests/Dockerfile that only sees the declared artifacts, so the agent
#         cannot touch the judge code, its interpreter or its expected values.
#         Harbor does not upload tests/ in this mode, so the image must own it.
#   Fix:  [verifier] environment_mode = "separate"; top-level
#         artifacts = [...]; tests/Dockerfile with `COPY test.sh /tests/test.sh`
#         and `COPY verifier/ /tests/verifier/` (or `COPY . /tests/`).
#   Basis: docs/task-format.md §1-§2; Harbor docs (verifier environment).
# Docs: TASK_REVIEW_AUTOMATION.md#check-separate-verifier

. "$(cd "$(dirname "$0")" && pwd)/lib/common.sh"

core() {
    "$PY" -B - "$CI_CHECKS_DIR/lib" "$@" <<'PYEOF'
import os, sys, tomllib
sys.path.insert(0, sys.argv[1])
from dockerfile import instructions, copy_sources
failed = False

def fail(t, msg):
    global failed
    failed = True
    print(f"FAIL {t}: {msg}")

def norm(p):
    p = p.replace("\\", "/")
    while "//" in p:
        p = p.replace("//", "/")
    return p.rstrip("/") or "/"

for t in sys.argv[2:]:
    toml = os.path.join(t, "task.toml")
    if not os.path.isfile(toml):
        fail(t, "missing task.toml"); continue
    try:
        with open(toml, "rb") as f:
            data = tomllib.load(f)
    except Exception as e:  # noqa: BLE001
        fail(t, f"task.toml does not parse: {e}"); continue
    ver = data.get("verifier", {})
    mode = ver.get("environment_mode") if isinstance(ver, dict) else None
    if mode is None:
        fail(t, "task.toml: [verifier] environment_mode is not set (defaults to shared); set it to \"separate\""); continue
    if mode != "separate":
        fail(t, f"task.toml: [verifier] environment_mode = \"{mode}\" (must be \"separate\")"); continue
    if "artifacts" in ver:
        fail(t, "task.toml: artifacts is under [verifier]; move it to the top level (Harbor ignores [verifier].artifacts)"); continue
    df = os.path.join(t, "tests", "Dockerfile")
    if not os.path.isfile(df):
        fail(t, "missing tests/Dockerfile (judge image spec required in separate mode)"); continue
    into_tests = False
    test_sh = False
    for n, ins, args in instructions(df):
        if ins not in ("COPY", "ADD"):
            continue
        srcs, dest, flags = copy_sources(args)
        if any(f.startswith("--from") for f in flags):
            continue
        d = norm(dest)
        if d == "/tests" or d.startswith("/tests/"):
            into_tests = True
            for s in srcs:
                s2 = norm(s)
                if s2 in (".", "./") and d == "/tests":
                    test_sh = True
                elif os.path.basename(s2) == "test.sh" and (d == "/tests" or d == "/tests/test.sh"):
                    test_sh = True
    if not into_tests:
        fail(t, "tests/Dockerfile has no COPY/ADD into /tests (separate mode does not upload tests/; the image must own /tests)")
    elif not test_sh:
        fail(t, "tests/Dockerfile never places test.sh at /tests/test.sh (use `COPY test.sh /tests/test.sh` or `COPY . /tests/`)")
sys.exit(1 if failed else 0)
PYEOF
}

ws_run check-separate-verifier core "$@"
