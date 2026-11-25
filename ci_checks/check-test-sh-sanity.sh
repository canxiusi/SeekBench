#!/usr/bin/env bash
# Copyright (c) Terminal-Bench-Science / harbor-framework benchmark-template authors.
# Licensed under the Apache License, Version 2.0 (the "License"); you may not use
# this file except in compliance with the License. You may obtain a copy at
#     http://www.apache.org/licenses/LICENSE-2.0
# Unless required by applicable law or agreed to in writing, software distributed
# under the License is distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR
# CONDITIONS OF ANY KIND, either express or implied.
# Source: terminal-bench-science ci_checks/check-test-sh-sanity.sh (commit 48c413db).
# Modified for SeekBench: kept the shared-mode isolation rule (uv/npm/pnpm
# or an explicit "global"/"system-wide" statement) and added the basic sanity
# items every judge entry point needs: present, shebang, LF line endings,
# shell syntax (`bash -n`); contract of ci_checks/lib/common.sh.
#
# check-test-sh-sanity
#   What: tests/test.sh exists; line 1 is a `#!` shebang naming sh or bash; no
#         CR characters; `bash -n` accepts it (also for #!/bin/sh: dash-only
#         incompatibilities are not detected);
#         if the task is NOT in separate verifier mode, test.sh must isolate its
#         dependencies with uv / npm / npx / pnpm, or task.toml / instruction.md
#         must say the install is global / system-wide.
#   Why:  test.sh is the only judge entry point Harbor calls; a CRLF file or a
#         syntax error turns every trial into a judge error that looks like an
#         agent failure. In shared mode the judge would otherwise reuse the
#         agent-mutated interpreter.
#   Fix:  `#!/bin/bash` on line 1, save with LF endings, run `bash -n tests/test.sh`;
#         prefer [verifier] environment_mode = "separate".
#   Basis: docs/task-format.md §1; TBS check-test-sh-sanity.
# Docs: TASK_REVIEW_AUTOMATION.md#check-test-sh-sanity

. "$(cd "$(dirname "$0")" && pwd)/lib/common.sh"

core() {
    "$PY" -B - "$@" <<'PYEOF'
import os, re, subprocess, sys, tomllib
failed = False

def fail(t, msg):
    global failed
    failed = True
    print(f"FAIL {t}: {msg}")

for t in sys.argv[1:]:
    f = os.path.join(t, "tests", "test.sh")
    if not os.path.isfile(f):
        fail(t, "missing tests/test.sh (the judge entry point)")
        continue
    data = open(f, "rb").read()
    first = data.split(b"\n", 1)[0].decode("utf-8", "replace").strip()
    m = re.match(r"^#!\s*(\S+)(?:\s+(\S+))?", first)
    shell = None
    if not m:
        fail(t, "tests/test.sh line 1 is not a shebang (use #!/bin/bash)")
    else:
        prog = os.path.basename(m.group(1))
        if prog == "env" and m.group(2):
            prog = os.path.basename(m.group(2))
        if prog in ("bash", "sh"):
            shell = prog
        else:
            fail(t, f"tests/test.sh shebang '{first}' is not sh or bash")
    if b"\r" in data:
        fail(t, "tests/test.sh contains CR characters (CRLF line endings); save with LF")
    elif shell:
        # always `bash -n`: /bin/sh is bash on macOS but dash on Debian/Ubuntu, so
        # `sh -n` would give host-dependent verdicts; bash accepts POSIX sh.
        r = subprocess.run(["bash", "-n", f], capture_output=True, text=True)
        if r.returncode != 0:
            msg = (r.stderr or r.stdout).strip().splitlines()
            fail(t, f"tests/test.sh does not pass `bash -n`: {msg[0][:200] if msg else 'syntax error'}")
    mode = None
    toml = os.path.join(t, "task.toml")
    if os.path.isfile(toml):
        try:
            with open(toml, "rb") as fh:
                mode = tomllib.load(fh).get("verifier", {}).get("environment_mode")
        except Exception:  # noqa: BLE001  (parse errors belong to other checks)
            mode = None
    if mode != "separate":
        text = data.decode("utf-8", "replace")
        if re.search(r"\buv\b", text) or re.search(r"\b(npm|npx|pnpm)\b", text):
            continue
        glob_ok = False
        for side in ("task.toml", "instruction.md"):
            p = os.path.join(t, side)
            if os.path.isfile(p) and re.search(r"global|system-wide", open(p, encoding="utf-8", errors="replace").read(), re.I):
                glob_ok = True
        if not glob_ok:
            fail(t, "shared verifier mode and tests/test.sh has no uv/npm/npx/pnpm isolation; use environment_mode = \"separate\" (recommended) or isolate the judge's dependencies")
sys.exit(1 if failed else 0)
PYEOF
}

ws_run check-test-sh-sanity core "$@"
