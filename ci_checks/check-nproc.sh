#!/usr/bin/env bash
# Copyright (c) Terminal-Bench-Science / harbor-framework benchmark-template authors.
# Licensed under the Apache License, Version 2.0 (the "License"); you may not use
# this file except in compliance with the License. You may obtain a copy at
#     http://www.apache.org/licenses/LICENSE-2.0
# Unless required by applicable law or agreed to in writing, software distributed
# under the License is distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR
# CONDITIONS OF ANY KIND, either express or implied.
# Source: terminal-bench-science ci_checks/check-nproc.sh (commit 48c413db).
# Modified for SeekBench: also scans the shell scripts directly under
# environment/ and tests/ (our images run helpers such as verify-image.sh);
# Python os.cpu_count() is not covered; contract of ci_checks/lib/common.sh.
# Note: "NPROC" in our judges
# is the RLIMIT_NPROC process limit, unrelated to the `nproc` command; only the
# command is flagged.
#
# check-nproc
#   What: no bare `nproc` call (`$(nproc)`, `` `nproc` ``, `X=nproc`, `; nproc`,
#         ...) in environment/Dockerfile, tests/Dockerfile, solution/solve.sh,
#         or any *.sh directly under environment/, tests/ (incl. test.sh).
#         `nproc --all` / `nproc --help` are allowed; comments are ignored.
#   Why:  inside a container `nproc` reports the host CPU count, not the
#         task's cpus limit; `make -j$(nproc)` over-subscribes and OOMs or
#         times out on large hosts only, i.e. a host-dependent score.
#   Fix:  use the literal [environment].cpus / [verifier.environment].cpus
#         value from task.toml, or a fixed small number.
#   Basis: TBS check-nproc.
# Docs: TASK_REVIEW_AUTOMATION.md#check-nproc

. "$(cd "$(dirname "$0")" && pwd)/lib/common.sh"

core() {
    "$PY" -B - "$@" <<'PYEOF'
import glob, os, re, sys
PATTERNS = [
    re.compile(r"\$\(\s*nproc\b(?!\s*(?:--all|--help)\b)"),
    re.compile(r"\x60\s*nproc\b(?!\s*(?:--all|--help)\b)"),
    re.compile(r"(^|[\s;&|=(])nproc\b(?!\s*(?:--all|--help)\b)"),
]
failed = False
for t in sys.argv[1:]:
    cands = [os.path.join(t, r) for r in ("environment/Dockerfile", "tests/Dockerfile", "solution/solve.sh")]
    cands += sorted(glob.glob(os.path.join(t, "environment", "*.sh")))
    cands += sorted(glob.glob(os.path.join(t, "tests", "*.sh")))
    seen = set()
    for p in cands:
        if p in seen or not os.path.isfile(p):
            continue
        seen.add(p)
        rel = os.path.relpath(p, t)
        with open(p, encoding="utf-8", errors="replace") as fh:
            for n, raw in enumerate(fh, 1):
                code = raw.rstrip("\n").split("#", 1)[0]
                if not code.strip():
                    continue
                if any(pat.search(code) for pat in PATTERNS):
                    failed = True
                    print(f"FAIL {t}: {rel}:{n}: bare nproc (returns the host CPU count inside a container): {raw.strip()[:160]}")
sys.exit(1 if failed else 0)
PYEOF
}

ws_run check-nproc core "$@"
